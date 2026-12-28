// ChatGPT-like Chat Interface JavaScript

const API_BASE = '/api';
let primaryAgentData = null;
let primaryAgentUnread = false;
let primaryAgentWorking = false;
let primaryActivityRevision = 0;
let primaryBadgePollInFlight = false;
let primaryAvatarSaving = false;
let currentChatId = null;   // chat currently displayed (view)
let loadedChatId = null;   // chat that is "loaded" - messages go here, input shown (matches native chat.py)
let agentCurrentChatId = null;   // chat currently loaded in the voice agent (from desktop); used to show "In agent" in sidebar
let chatActivationInFlight = false; // Prevent sends while the selected chat is hot-swapping into the agent.
let currentChatSettings = null;
let currentActiveTurn = null;
let turnElapsedTimer = null;
const chatTurnStateById = new Map();
let isStreaming = false;
let streamAbortController = null;   // abort controller for current stream (cancel button)
let contextMenuChatId = null;
let chatWs = null;
let chatWsSubscribedId = null;
let chatWsReconnectTimer = null;
let chatWsReconnectDelay = 1000; // ms, doubles on each failure up to 30s
let chatWsHeartbeatTimer = null;
let chatWsLastPongAt = 0;
const CHAT_WS_HEARTBEAT_MS = 15000;
const CHAT_WS_STALE_MS = 45000;
const _agentStreamWaiters = new Map();

function _setAgentStreamWaiter(chatId, token, resolve) {
    _agentStreamWaiters.set(Number(chatId), { token, resolve });
}

function _clearAgentStreamWaiter(chatId, resolve) {
    const key = Number(chatId);
    const current = _agentStreamWaiters.get(key);
    if (current && (!resolve || current.resolve === resolve)) _agentStreamWaiters.delete(key);
}

function _resolveAgentStreamWaiter(chatId) {
    const key = Number(chatId);
    const current = _agentStreamWaiters.get(key);
    if (!current || current.token !== _streamToken) return false;
    _agentStreamWaiters.delete(key);
    current.resolve();
    return true;
}
let queuedTranscriptionStatusUpdate = null;
let transcriptionStatusFlushScheduled = false;
/** When non-null, we are showing a streamed assistant message for this chat (PTT/voice). */
let streamingChatId = null;
/** Plain text of the last reply finalized in stream_finished — suppress duplicate assistant message_added / poll rows. */
let _lastStreamFinalizedPlain = null;
/** True when this chat was loaded with skipLoadInAgent (new chat from modal). POST /agent-conversations already hot-swapped the agent; first send must NOT call load-in-agent (would interrupt_tts and kill in-flight first reply). */
let loadedChatSkippedLoadInAgent = false;
/** Monotonically increasing token; each poll/stream registers its token and checks it's still current before resolving. Prevents stale polls from old chats firing on new chats. */
let _streamToken = 0;
/** Sequence counter for selectChat — only the latest call renders its result. */
let _selectSeq = 0;
/** If desktop voice/PTT is talking through the starred agent while another thread is open, view the starred one so the transcript is visible. */
function _ensureViewingLiveChatForVoice(chatId) {
    if (chatId == null || loadedChatId == null) return;
    if (Number(chatId) !== Number(loadedChatId)) return;
    if (Number(currentChatId) === Number(chatId)) return;
    selectChat(Number(chatId));
}
/** Guard against double-clicking "+" creating two chats simultaneously. */
let _createChatGuard = false;
let _agentModalInitialized = false;

/** Persist active chat for Kanban ticket creation / lane-move notices (cross-tab). */
const KANBAN_SOURCE_CHAT_STORAGE_KEY = 'decisions_source_chat_id';
const LIVE_CHAT_STATE_STORAGE_KEY = 'decisions_live_chat_state_v1';
const LIVE_CHAT_STATE_MAX_AGE_MS = 10 * 60 * 1000;

function syncKanbanSourceChatContext() {
    try {
        const id = loadedChatId != null ? loadedChatId : currentChatId;
        if (id != null && Number(id) >= 1) {
            sessionStorage.setItem(KANBAN_SOURCE_CHAT_STORAGE_KEY, String(Number(id)));
        } else {
            sessionStorage.removeItem(KANBAN_SOURCE_CHAT_STORAGE_KEY);
        }
    } catch (e) { /* ignore private mode / quota */ }
}

window.DecisionsWebChat = window.DecisionsWebChat || {};
window.DecisionsWebChat.getSourceChatIdForTickets = function () {
    try {
        const id = loadedChatId != null ? loadedChatId : currentChatId;
        if (id != null && Number(id) >= 1) return Number(id);
        const raw = sessionStorage.getItem(KANBAN_SOURCE_CHAT_STORAGE_KEY);
        if (raw) {
            const n = parseInt(raw, 10);
            if (!isNaN(n) && n >= 1) return n;
        }
    } catch (e) { /* ignore */ }
    return null;
};

function _loadLiveChatStateMap() {
    try {
        const raw = sessionStorage.getItem(LIVE_CHAT_STATE_STORAGE_KEY);
        if (!raw) return {};
        const data = JSON.parse(raw);
        return data && typeof data === 'object' ? data : {};
    } catch (e) {
        return {};
    }
}

function _saveLiveChatStateMap(map) {
    try {
        sessionStorage.setItem(LIVE_CHAT_STATE_STORAGE_KEY, JSON.stringify(map || {}));
    } catch (e) { /* ignore private mode / quota */ }
}

function _getLiveChatState(chatId) {
    if (chatId == null) return null;
    const key = String(chatId);
    const state = _loadLiveChatStateMap()[key];
    if (!state || typeof state !== 'object') return null;
    const updatedAt = Number(state.updatedAt || 0);
    if (!updatedAt || (Date.now() - updatedAt) > LIVE_CHAT_STATE_MAX_AGE_MS) {
        _clearLiveChatState(chatId);
        return null;
    }
    return state;
}

function _updateLiveChatState(chatId, patch) {
    if (chatId == null) return;
    const key = String(chatId);
    const map = _loadLiveChatStateMap();
    const previous = map[key];
    map[key] = {
        ...(previous && typeof previous === 'object' ? previous : {}),
        ...(patch && typeof patch === 'object' ? patch : {}),
        updatedAt: Date.now()
    };
    _saveLiveChatStateMap(map);
}

function _clearLiveChatState(chatId) {
    if (chatId == null) return;
    const key = String(chatId);
    const map = _loadLiveChatStateMap();
    if (!(key in map)) return;
    delete map[key];
    _saveLiveChatStateMap(map);
}

function _setLivePreviewState(text) {
    if (currentChatId == null) return;
    const plain = _normalizeMsgPlain(text);
    if (!plain) return;
    _updateLiveChatState(currentChatId, {
        pendingUserText: plain,
        pendingUserPhase: 'preview'
    });
}

function _setCommittedLiveUserState(text) {
    if (currentChatId == null) return;
    const plain = _normalizeMsgPlain(text);
    if (!plain) return;
    _updateLiveChatState(currentChatId, {
        pendingUserText: plain,
        pendingUserPhase: 'committed'
    });
}

function _acknowledgePersistedLiveUser(chatId, text) {
    const plain = _normalizeMsgPlain(text);
    const state = _getLiveChatState(chatId);
    if (!state || !plain || _normalizeMsgPlain(state.pendingUserText || '') !== plain) return;
    if (state.assistantStreaming) {
        _updateLiveChatState(chatId, {
            pendingUserText: '',
            pendingUserPhase: null
        });
        return;
    }
    _clearLiveChatState(chatId);
}

function _setLiveAssistantStreaming(chatId, text = '') {
    if (chatId == null) return;
    _updateLiveChatState(chatId, {
        assistantStreaming: true,
        assistantText: String(text || '')
    });
}

function _appendLiveAssistantStreamText(chatId, text) {
    if (chatId == null || !text) return;
    const state = _getLiveChatState(chatId) || {};
    _updateLiveChatState(chatId, {
        assistantStreaming: true,
        assistantText: String(state.assistantText || '') + String(text)
    });
}

function _clearLiveAssistantStreaming(chatId) {
    const state = _getLiveChatState(chatId);
    if (!state) return;
    const pendingUserText = _normalizeMsgPlain(state.pendingUserText || '');
    if (pendingUserText) {
        _updateLiveChatState(chatId, {
            assistantStreaming: false,
            assistantText: ''
        });
        return;
    }
    _clearLiveChatState(chatId);
}

function _messagesEndWithAssistant(messages) {
    if (!Array.isArray(messages) || !messages.length) return false;
    for (let i = messages.length - 1; i >= 0; i--) {
        const message = messages[i] || {};
        if (message.role === 'tool') continue;
        return message.role === 'assistant' && Boolean(_normalizeMsgPlain(message.content || ''));
    }
    return false;
}

function _hasActiveAssistantStreamForCurrentChat() {
    if (currentChatId == null) return false;
    if (isStreaming && streamingChatId === currentChatId) return true;
    const state = _getLiveChatState(currentChatId);
    return Boolean(state && state.assistantStreaming);
}

function _hasLiveTranscriptionStateForCurrentChat() {
    if (currentChatId == null) return false;
    const state = _getLiveChatState(currentChatId);
    return Boolean(
        state
        && state.pendingUserPhase === 'preview'
        && _normalizeMsgPlain(state.pendingUserText || '')
    );
}

function _pendingLiveTranscriptionPlainForCurrentChat() {
    if (currentChatId == null) return '';
    const state = _getLiveChatState(currentChatId);
    if (!state || state.pendingUserPhase !== 'preview') return '';
    return _normalizeMsgPlain(state.pendingUserText || '');
}

function _messagesContainUserPlain(messages, plain) {
    if (!plain || !Array.isArray(messages)) return false;
    return messages.some(msg => (
        msg
        && msg.role === 'user'
        && _normalizeMsgPlain(msg.content || '') === plain
    ));
}

// DOM Elements
const sidebar = document.getElementById('sidebar');
const chatList = document.getElementById('chatList');
const mainContent = document.getElementById('mainContent');
const emptyState = document.getElementById('emptyState');
const chatMessages = document.getElementById('chatMessages');
const inputContainer = document.getElementById('inputContainer');
const messageInput = document.getElementById('messageInput');
const sendButton = document.getElementById('sendButton');
const speakerToggle = document.getElementById('speakerToggle');
const inputLoadButton = document.getElementById('inputLoadButton');
let ttsEnabled = true;
let transcriptionStatusTimer = null;
/** Updates the clock in the live STT preview row every second (same styling as message timestamps). */
let _sttPreviewClockInterval = null;
const newChatBtn = document.getElementById('newChatBtn');
const chatSettingsHeader = document.getElementById('chatSettingsHeader');

// Disable input until empty state is shown or a chat is selected/loaded
messageInput.disabled = true;
messageInput.placeholder = 'Loading...';
sendButton.disabled = true;

// Modal Elements
const newChatModal = document.getElementById('newChatModal');
const modalClose = document.getElementById('modalClose');
const chatContextMenu = document.getElementById('chatContextMenu');
const modalCancel = document.getElementById('modalCancel');
const modalCreate = document.getElementById('modalCreate');
const llmProviderSelect = document.getElementById('llmProvider');
const llmModelSelect = document.getElementById('llmModel');
const voiceProviderSelect = document.getElementById('voiceProvider');
const voiceModelSelect = document.getElementById('voiceModel');
const startingQuestionInput = document.getElementById('startingQuestion');
const configureChatButton = document.getElementById('configureChatButton');
const chatMoreButton = document.getElementById('chatMoreButton');
const benchmarkInfoButton = document.getElementById('benchmarkInfoButton');
const chatConfigModal = document.getElementById('chatConfigModal');
const chatConfigClose = document.getElementById('chatConfigClose');
const chatConfigCancel = document.getElementById('chatConfigCancel');
const chatConfigSave = document.getElementById('chatConfigSave');
const chatConfigLlmProvider = document.getElementById('chatConfigLlmProvider');
const chatConfigLlmModel = document.getElementById('chatConfigLlmModel');
const chatConfigVoiceProvider = document.getElementById('chatConfigVoiceProvider');
const chatConfigVoiceModel = document.getElementById('chatConfigVoiceModel');
const chatConfigStatus = document.getElementById('chatConfigStatus');
let _chatConfigBaseline = null;
let chatConfigReturnFocus = null;
const headerLlmSummary = document.getElementById('headerLlmSummary');
const headerVoiceSummary = document.getElementById('headerVoiceSummary');
const voiceUsageMeter = document.getElementById('voiceUsageMeter');
const voiceUsageFill = document.getElementById('voiceUsageFill');
const voiceUsageText = document.getElementById('voiceUsageText');
const contextRing = document.getElementById('contextRing');

let _autoCompactInFlight = false;
let _lastAutoCompactKey = null;
let _headerStatsTimer = null;
let _headerUsageCacheKey = null;
let _headerUsageFetchedAt = 0;
let _llmUsageTooltip = '';

// Read-aloud player
const ttsPlayerCard = document.getElementById('ttsPlayerCard');
const ttsPlayerClose = document.getElementById('ttsPlayerClose');
const ttsPlayerAudio = document.getElementById('ttsPlayerAudio');
const ttsPlayerSeek = document.getElementById('ttsPlayerSeek');
const ttsPlayerTime = document.getElementById('ttsPlayerTime');
const ttsPlayerPlay = document.getElementById('ttsPlayerPlay');
const ttsPlayerPause = document.getElementById('ttsPlayerPause');
const ttsPlayerStop = document.getElementById('ttsPlayerStop');
const ttsPlayerSpeed = document.getElementById('ttsPlayerSpeed');
const ttsPlayerDownload = document.getElementById('ttsPlayerDownload');
let ttsPlayerBlob = null;
let ttsPlayerObjectURL = null;
let ttsPlaybackRequest = null;
let ttsPlaybackButton = null;
/** Filename for download: tts_<timestamp>.mp3, set when loading blob */
let ttsPlayerDownloadFilename = 'tts.wav';

// Cached TTS providers from backend (populated on first use, coalesced across callers)
let _ttsProviders = null;
let _ttsProvidersPromise = null;

async function _ensureTTSProviders() {
    if (_ttsProviders) return _ttsProviders;
    if (_ttsProvidersPromise) return _ttsProvidersPromise;
    _ttsProvidersPromise = (async () => {
        try {
            const resp = await fetch('/api/tts/providers', { cache: 'no-store' });
            if (resp.ok) _ttsProviders = await resp.json();
        } catch (e) {
            console.error('Failed to load TTS providers:', e);
        }
        if (!_ttsProviders) _ttsProviders = [];
        return _ttsProviders;
    })();
    try {
        return await _ttsProvidersPromise;
    } finally {
        _ttsProvidersPromise = null;
    }
}

function invalidateTTSProvidersCache() {
    _ttsProviders = null;
    _ttsProvidersPromise = null;
}

/** Voice provider options from GET /api/tts/providers — same registry as Settings → General. */
function populateChatVoiceProviderSelect(selectEl) {
    if (!selectEl) return;
    if (!_ttsProviders || !_ttsProviders.length) {
        selectEl.innerHTML = '<option value="">No voice providers available</option>';
        return;
    }
    selectEl.innerHTML = _ttsProviders.map(p =>
        `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`
    ).join('');
}

/** Voice rows from cached provider payload (avoids extra /api/voices fetch when registry has voices). */
function chatVoiceOptionHtml(voice) {
    const id = voice && typeof voice === 'object' ? (voice.id || '') : voice;
    const name = voice && typeof voice === 'object' ? (voice.name || voice.id || '') : voice;
    const attrs = [`value="${escapeHtml(id || '')}"`];
    if (voice && typeof voice === 'object') {
        if (voice.custom) attrs.push('data-custom="1"');
        if (voice.custom_voice_id) attrs.push(`data-custom-voice-id="${escapeHtml(String(voice.custom_voice_id))}"`);
        if (voice.provider_voice_id) attrs.push(`data-provider-voice-id="${escapeHtml(voice.provider_voice_id)}"`);
        if (voice.custom_source) attrs.push(`data-custom-source="${escapeHtml(voice.custom_source)}"`);
    }
    return `<option ${attrs.join(' ')}>${escapeHtml(name || id || '')}</option>`;
}

function populateChatVoiceModelSelectForEl(modelSelectEl, providerId) {
    if (!modelSelectEl) return;
    const provider = _ttsProviders && _ttsProviders.find(p => p.id === providerId);
    const voices = provider && Array.isArray(provider.voices) ? provider.voices : [];
    if (voices.length) {
        modelSelectEl.innerHTML = voices.map(chatVoiceOptionHtml).join('');
    } else {
        modelSelectEl.innerHTML = '<option value="">No voices available</option>';
    }
}

/** Saved voice_provider only if present in verified registry list; else first available. */
function resolvedVoiceProviderForChat(generalData) {
    const preferred = canonicalVoiceProviderForSelect(generalData);
    if (_ttsProviders && _ttsProviders.length) {
        if (_ttsProviders.some(p => p.id === preferred)) return preferred;
        return _ttsProviders[0].id;
    }
    return preferred;
}

function getVoiceSettingsKey(voiceProvider) {
    if (_ttsProviders) {
        const provider = _ttsProviders.find(p => p.id === voiceProvider);
        if (provider && provider.settings_key) return provider.settings_key;
    }
    return voiceProvider + '_voice';  // fallback
}

/** Sync chat configure TTS choice to global Settings (General) so GET /api/general restores it. */
async function persistGlobalVoiceToSettings(voiceProvider, voiceModel) {
    const vp = (voiceProvider || '').trim();
    const vm = (voiceModel || '').trim();
    if (!vp || !vm) return;
    try {
        const r = await fetch('/api/general/voice-selection', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ voice_provider: vp, voice_model: vm }),
        });
        if (!r.ok) {
            const err = await r.json().catch(() => ({}));
            console.warn('persistGlobalVoiceToSettings failed:', r.status, err);
        }
    } catch (e) {
        console.warn('persistGlobalVoiceToSettings failed:', e);
    }
}

function providerIdFromRegistry(value, providers) {
    const raw = (value || '').toString().trim();
    if (!raw || !Array.isArray(providers)) return '';
    const lower = raw.toLowerCase();
    const key = lower.replace(/\([^)]*\)/g, '').replace(/[^a-z0-9]/g, '');
    const match = providers.find(provider => {
        const id = (provider?.id || '').toString().trim().toLowerCase();
        const name = (provider?.name || '').toString().trim().toLowerCase();
        if (id === lower || name === lower) return true;
        const idKey = id.replace(/[^a-z0-9]/g, '');
        const nameKey = name.replace(/\([^)]*\)/g, '').replace(/[^a-z0-9]/g, '');
        return Boolean(key) && (idKey === key || nameKey === key);
    });
    return match?.id || '';
}

/** Align saved Settings voice fields with modal <option value="id"> (handles legacy display strings). */
function canonicalVoiceProviderForSelect(generalData) {
    const raw = generalData && (generalData.tts_provider || generalData.voice_provider);
    if (!raw || raw === '—') return 'kokoro';
    return providerIdFromRegistry(raw, _ttsProviders) || String(raw).toLowerCase().trim();
}

// Listen for provider changes from the settings page (cross-tab via BroadcastChannel)
try {
    const _providersBc = new BroadcastChannel('providers-changed');
    _providersBc.onmessage = function(ev) {
        if (ev.data && ev.data.type === 'thirdparty-providers-changed') {
            console.log('Third-party providers changed (cross-tab) — refreshing configure forms');
            invalidateTTSProvidersCache();
            if (typeof loadDefaultSettings === 'function') loadDefaultSettings();
            if (typeof loadEmptyStateDropdowns === 'function') loadEmptyStateDropdowns();
        }
    };
} catch (_) { /* BroadcastChannel not supported — no-op */ }

/**
 * Resolve LLM + voice from Settings (same sources as createDefaultChat).
 * Fills first available model/voice when settings omit them so first-send works without the modal.
 */
async function fetchDefaultsForNewChat() {
    let provider = 'ollama';
    let model_name = null;
    let voice_provider = 'kokoro';
    let voice_model = null;
    try {
        await _ensureTTSProviders();
        const [llmsRes, generalRes] = await Promise.all([
            fetch('/api/llms'),
            fetch('/api/general')
        ]);
        if (llmsRes.ok) {
            const llms = await llmsRes.json();
            const p = (llms.conversational_provider || 'ollama').toString().toLowerCase();
            const m = (llms.conversational_model || '').trim();
            if (p) provider = p;
            if (m && m !== '—') model_name = m;
        }
        if (generalRes.ok) {
            const general = await generalRes.json();
            voice_provider = resolvedVoiceProviderForChat(general);
            const key = getVoiceSettingsKey(voice_provider);
            const v = (general[key] || '').trim();
            if (v && v !== '—') voice_model = v;
        }
    } catch (e) {
        console.warn('fetchDefaultsForNewChat settings fetch failed:', e);
    }
    if (!model_name && provider) {
        try {
            const providerId = providerIdFromDisplay(provider);
            const response = await fetch(`/api/llms/models?type=conversational&provider=${encodeURIComponent(providerId)}`);
            const data = await response.json();
            const models = data.models || [];
            if (models.length) {
                const first = models[0];
                model_name = String(first.id || first || '').trim();
            }
        } catch (_) {}
    }
    if (!voice_model && voice_provider) {
        try {
            const response = await fetch(`/api/voices/${encodeURIComponent(voice_provider)}`);
            const data = await response.json();
            const voices = Array.isArray(data) ? data : (data.voices || data.chats || []);
            if (voices.length) {
                const first = voices[0];
                voice_model = String(first.id || first || '').trim();
            }
        } catch (_) {}
    }
    return { provider, model_name, voice_provider, voice_model };
}

// Create one chat with default config when there are no chats. Uses Settings API (LLM + voice from Settings).
// We do not pass starting_question so the backend adds the welcome message "How can I help you today?"
async function createDefaultChat() {
    const d = await fetchDefaultsForNewChat();
    const body = {
        title: 'New conversation',
        provider: d.provider,
        voice_provider: d.voice_provider,
        voice_model: d.voice_model
    };
    if (d.model_name) body.model_name = d.model_name;
    try {
        const response = await fetch(`${API_BASE}/agent-conversations`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        if (!response.ok) {
            const err = await response.text();
            console.error('Create default chat failed:', response.status, err);
            return null;
        }
        const data = await response.json();
        return data.id || null;
    } catch (e) {
        console.error('Error creating default chat:', e);
        return null;
    }
}

// Initialize
document.addEventListener('DOMContentLoaded', () => {
    setupEventListeners();
    if (typeof initTTSPlayer === 'function') initTTSPlayer();
    _ensureTTSProviders();
    loadDefaultSettings();
    loadAssistantAvatarSkin();

    loadChats().then(async (data) => {
        const params = new URLSearchParams(window.location.search);
        const idParam = params.get('id');
        const chats = (data && data.chats) || [];
        const liveId = data && data.agent_current_chat_id != null ? Number(data.agent_current_chat_id) : null;
        // Star = loaded = live agent. Restore that first so a viewed thread cannot look like the speaker.
        if (liveId && !Number.isNaN(liveId) && chats.some(c => c.id === liveId)) {
            loadedChatId = liveId;
            agentCurrentChatId = liveId;
            updateActiveChat();
        }
        if (idParam) {
            const chatId = parseInt(idParam, 10);
            const fromCreate = params.get('from_create') === '1';
            if (!isNaN(chatId)) {
                if (fromCreate) await loadChat(chatId, { skipLoadInAgent: true });
                else await selectChat(chatId);
            }
        } else if (chats.length === 0) {
            // Show empty state so user can select provider/model/voice before first chat
            showEmptyState();
        } else {
            // last_chat_id is the viewed thread only; never a live-agent fallback.
            const lastId = data && data.last_chat_id != null ? Number(data.last_chat_id) : null;
            if (!isNaN(lastId) && lastId && chats.some(c => c.id === lastId)) {
                await selectChat(lastId);
            } else if (liveId && chats.some(c => c.id === liveId)) {
                await selectChat(liveId);
            }
        }
        syncKanbanSourceChatContext();
        if (params.get('create_agent') === '1') {
            params.delete('create_agent');
            const cleanQuery = params.toString();
            const cleanUrl = window.location.pathname + (cleanQuery ? `?${cleanQuery}` : '') + window.location.hash;
            window.history.replaceState({}, '', cleanUrl);
            showNewChatModal();
        }
    });
});

// Event Listeners
function setupEventListeners() {
    newChatBtn.addEventListener('click', () => showNewChatModal());
    sendButton.addEventListener('click', () => sendMessage());
    const turnStopButton = document.getElementById('turnStopButton');
    if (turnStopButton) turnStopButton.addEventListener('click', () => cancelStream());
    if (speakerToggle) {
        speakerToggle.addEventListener('click', () => {
            ttsEnabled = !ttsEnabled;
            speakerToggle.setAttribute('aria-pressed', ttsEnabled ? 'true' : 'false');
            speakerToggle.title = ttsEnabled ? 'Read response aloud (TTS)' : 'TTS off – text only';
        });
    }
    messageInput.addEventListener('keydown', handleInputKeydown);
    messageInput.addEventListener('input', handleInputChange);
    // Modal event listeners
    modalClose.addEventListener('click', hideNewChatModal);
    modalCancel.addEventListener('click', hideNewChatModal);
    modalCreate.addEventListener('click', createNewChatWithSettings);
    llmProviderSelect.addEventListener('change', () => {
        loadLlmModels(llmProviderSelect.value);
        toggleModalOllamaPullBtn();
    });
    if (llmModelSelect) {
        llmModelSelect.addEventListener('change', () => {
            applyChatS2sLocksForModelSelect(llmModelSelect);
        });
    }
    if (voiceProviderSelect) {
        voiceProviderSelect.addEventListener('change', async () => {
            await loadVoiceModels(voiceProviderSelect.value);
        });
    }
    // Create-agent choices stay local to the form until its profile is saved.
    if (configureChatButton) configureChatButton.addEventListener('click', () => openChatConfigModal());
    if (benchmarkInfoButton) benchmarkInfoButton.addEventListener('click', () => openChatBenchmarkInfoModal());
    if (chatMoreButton) chatMoreButton.addEventListener('click', (e) => {
        e.stopPropagation();
        if (!currentChatId) return;
        if (chatContextMenu?.style.display === 'block' && chatMoreButton.getAttribute('aria-expanded') === 'true') {
            hideChatContextMenu();
            return;
        }
        const rect = chatMoreButton.getBoundingClientRect();
        showChatContextMenu({ clientX: rect.right, clientY: rect.bottom + 4 }, currentChatId);
        chatMoreButton.setAttribute('aria-expanded', 'true');
        if (e.detail === 0) chatContextMenu.querySelector('[role="menuitem"]').focus();
    });
    if (chatMessages) {
        chatMessages.addEventListener('contextmenu', (e) => {
            if (!currentChatId) return;
            if (e.target && e.target.closest && e.target.closest('.message')) {
                e.preventDefault();
                showChatContextMenu(e, currentChatId);
            }
        });
        chatMessages.addEventListener('click', (e) => {
            const btn = e.target && e.target.closest ? e.target.closest('[data-mermaid-open]') : null;
            if (!btn) return;
            const block = btn.closest('[data-mermaid-code]');
            if (!block || !window.DecisionsMermaid) return;
            const raw = block.getAttribute('data-mermaid-code') || '';
            let code = '';
            try { code = decodeURIComponent(raw); } catch (_) { code = raw; }
            const labelEl = block.querySelector('.mermaid-inline-header span');
            const title = labelEl ? labelEl.textContent : 'Diagram';
            window.DecisionsMermaid.open({ code, title });
        });
        bindActivityToggleHandlers();
    }
    if (chatConfigClose) chatConfigClose.addEventListener('click', hideChatConfigModal);
    if (chatConfigCancel) chatConfigCancel.addEventListener('click', hideChatConfigModal);
    if (chatConfigSave) chatConfigSave.addEventListener('click', saveChatConfig);
    chatConfigModal?.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') {
            event.preventDefault();
            hideChatConfigModal();
        } else if (event.key === 'Tab') {
            const focusable = [...chatConfigModal.querySelectorAll('button, input, select, textarea, a[href]')]
                .filter(element => !element.disabled && element.tabIndex >= 0 && element.getClientRects().length);
            const edge = event.shiftKey ? focusable[0] : focusable.at(-1);
            if (event.target === edge) {
                event.preventDefault();
                (event.shiftKey ? focusable.at(-1) : focusable[0]).focus();
            }
        }
    });
    document.querySelectorAll('.chat-config-tabs').forEach(tabList => {
        const tabs = [...tabList.querySelectorAll('[role="tab"]')];
        tabs.forEach(tab => {
            tab.addEventListener('click', () => selectChatConfigTab(tab));
            tab.addEventListener('keydown', event => {
                const visibleTabs = tabs.filter(candidate => !candidate.hidden);
                const index = visibleTabs.indexOf(tab);
                const next = {
                    ArrowLeft: visibleTabs[(index - 1 + visibleTabs.length) % visibleTabs.length],
                    ArrowRight: visibleTabs[(index + 1) % visibleTabs.length],
                    Home: visibleTabs[0],
                    End: visibleTabs.at(-1),
                }[event.key];
                if (!next) return;
                event.preventDefault();
                selectChatConfigTab(next);
                next.focus();
            });
        });
    });
    document.getElementById('chatConfigDeleteAgent')?.addEventListener('click', async () => {
        const agentId = document.getElementById('chatConfigAgent').dataset.agentId;
        if (agentId && await deleteAgent(Number(agentId))) hideChatConfigModal();
    });
    if (chatConfigLlmProvider) {
        chatConfigLlmProvider.addEventListener('change', () => {
            loadLlmModelsInto(chatConfigLlmModel, chatConfigLlmProvider.value);
        });
    }
    if (chatConfigLlmModel) {
        chatConfigLlmModel.addEventListener('change', () => {
            applyChatS2sLocksForModelSelect(chatConfigLlmModel);
        });
    }
    if (chatConfigVoiceProvider) {
        chatConfigVoiceProvider.addEventListener('change', async () => {
            await reloadChatVoiceModels('chatConfig', chatConfigVoiceProvider.value);
            if (typeof updateChatVoiceButtons === 'function') updateChatVoiceButtons('chatConfig');
        });
    }

    const emptyStateLlmProvider = document.getElementById('emptyStateLlmProvider');
    const emptyStateLlmModel = document.getElementById('emptyStateLlmModel');
    const emptyStateVoiceProvider = document.getElementById('emptyStateVoiceProvider');
    const emptyStateVoiceModel = document.getElementById('emptyStateVoiceModel');
    if (emptyStateLlmProvider) emptyStateLlmProvider.addEventListener('change', () => {
        loadEmptyStateLlmModels(emptyStateLlmProvider.value);
        toggleEmptyStateOllamaPullBtn();
    });
    if (emptyStateLlmModel) {
        emptyStateLlmModel.addEventListener('change', () => {
            applyChatS2sLocksForModelSelect(emptyStateLlmModel);
        });
    }
    if (emptyStateVoiceProvider) {
        emptyStateVoiceProvider.addEventListener('change', async () => {
            await loadEmptyStateVoiceModels(emptyStateVoiceProvider.value);
            const vmEl = document.getElementById('emptyStateVoiceModel');
            await persistGlobalVoiceToSettings(emptyStateVoiceProvider.value, vmEl ? vmEl.value : '');
        });
    }
    if (emptyStateVoiceModel) {
        emptyStateVoiceModel.addEventListener('change', () => {
            const vpEl = document.getElementById('emptyStateVoiceProvider');
            persistGlobalVoiceToSettings(vpEl ? vpEl.value : '', emptyStateVoiceModel.value);
        });
    }

    const modalPlayVoiceBtn = document.getElementById('modalPlayVoiceBtn');
    if (modalPlayVoiceBtn) modalPlayVoiceBtn.addEventListener('click', () => playVoiceForContext('modal'));
    const emptyStatePlayVoiceBtn = document.getElementById('emptyStatePlayVoiceBtn');
    if (emptyStatePlayVoiceBtn) emptyStatePlayVoiceBtn.addEventListener('click', () => playVoiceForContext('emptyState'));
    const chatConfigPlayVoiceBtn = document.getElementById('chatConfigPlayVoiceBtn');
    if (chatConfigPlayVoiceBtn) chatConfigPlayVoiceBtn.addEventListener('click', () => playVoiceForContext('chatConfig'));

    // Modal should only close via Cancel, Close button, or Escape — NOT on overlay click
    // (removed: newChatModal background click handler)

    // Single view → load action, placed beside the composer.
    if (inputLoadButton) inputLoadButton.addEventListener('click', () => { if (currentChatId) loadAgentChat(currentChatId); });

    // Chat context menu: close on click outside
    if (chatContextMenu) {
        document.addEventListener('click', hideChatContextMenu);
        // Live replies can scroll the transcript while the user is choosing an action.
        for (const type of ['wheel', 'touchmove']) {
            document.addEventListener(type, (e) => {
                if (!chatContextMenu.contains(e.target)) hideChatContextMenu();
            }, { passive: true });
        }
        window.addEventListener('resize', hideChatContextMenu);
        chatContextMenu.addEventListener('click', (e) => e.stopPropagation());
        document.addEventListener('keydown', (e) => {
            if (chatContextMenu.style.display !== 'block') return;
            if (e.key === 'Escape' || e.key === 'Tab') {
                const fromHeader = chatMoreButton?.getAttribute('aria-expanded') === 'true';
                hideChatContextMenu();
                if (e.key === 'Escape') {
                    e.preventDefault();
                    if (fromHeader) chatMoreButton.focus();
                }
            } else if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault();
                const items = [...chatContextMenu.querySelectorAll('[role="menuitem"]:not([hidden])')];
                if (!items.length) return;
                const index = items.indexOf(document.activeElement);
                const next = index < 0 ? (e.key === 'ArrowDown' ? 0 : items.length - 1)
                    : (index + (e.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length;
                items[next].focus();
            }
        });
        chatContextMenu.querySelectorAll('.chat-context-menu-item').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.preventDefault();
                e.stopPropagation();
                const action = btn.getAttribute('data-action');
                const idStr = chatContextMenu.getAttribute('data-chat-id');
                const id = idStr ? parseInt(idStr, 10) : null;
                hideChatContextMenu();
                if (id == null || isNaN(id)) return;
                if (action === 'view') {
                    setTimeout(() => selectChat(id), 0);
                }
                if (action === 'load') {
                    setTimeout(() => loadAgentChat(id), 0);
                }
                if (action === 'set_orchestrator') {
                    const agentId = agentIdForChat(id);
                    if (agentId != null) setTimeout(() => makeAgentPrimary(agentId, id), 0);
                }
                if (action === 'configure') {
                    setTimeout(async () => {
                        if (currentChatId !== id) await selectChat(id);
                        openChatConfigModal(id);
                    }, 0);
                }
                if (action === 'compact') {
                    setTimeout(async () => {
                        if (currentChatId !== id) await selectChat(id);
                        compactCurrentChat(id);
                    }, 0);
                }
                if (action === 'fork') {
                    setTimeout(async () => {
                        if (currentChatId !== id) await selectChat(id);
                        forkCurrentChat(id);
                    }, 0);
                }
                if (action === 'rename') renameChat(id);
                if (action === 'delete') {
                    const agentId = agentIdForChat(id);
                    if (agentId != null) deleteAgent(agentId); else deleteChat(id);
                }
            });
        });
    }
}

function handleInputKeydown(e) {
    if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        e.stopPropagation();
        if (!messageInput.disabled && !sendButton.disabled && (!isStreaming || currentActiveTurn)) {
            sendMessage();
        }
    }
}

function handleInputChange() {
    // Auto-resize textarea
    messageInput.style.height = 'auto';
    messageInput.style.height = messageInput.scrollHeight + 'px';
    
    // Enable/disable send button
    const canReply = currentChatId == null || loadedChatId === currentChatId;
    sendButton.disabled = chatActivationInFlight || !canReply || !messageInput.value.trim() || (isStreaming && !currentActiveTurn);
}

function getChatWsUrl() {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const base = `${protocol}//${window.location.host}/api/ws`;
    const token = (window.DECISIONSAI_INTERNAL_API_TOKEN || '').trim();
    if (!token) return base;
    const separator = base.includes('?') ? '&' : '?';
    return `${base}${separator}internal_token=${encodeURIComponent(token)}`;
}

function stopChatWebSocket() {
    if (chatWsReconnectTimer) { clearTimeout(chatWsReconnectTimer); chatWsReconnectTimer = null; }
    if (chatWsHeartbeatTimer) { clearInterval(chatWsHeartbeatTimer); chatWsHeartbeatTimer = null; }
    chatWsReconnectDelay = 1000;
    if (chatWs) {
        chatWs.onclose = null; // prevent reconnect on intentional close
        chatWs.close();
        chatWs = null;
        chatWsSubscribedId = null;
    }
}

// Realtime WebSocket, streaming, and transcription status live in chat-realtime.js.

// Sidebar list, chat loading, and empty-state dropdowns live in chat-sidebar.js.
// Modal Ollama download and skin picker live in chat-modal-skins.js.
// Message rendering and formatting live in chat-messages.js.
// Durable multi-stage turn activity lives in chat-turn-activity.js.
// Message sending, polling, and model selectors live in chat-messaging.js.
// Voice preview, default settings, and agent config modals live in chat-config-modal.js.
// Multi-agent roster and drag ordering live in chat-roster.js.
