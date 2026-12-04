// Custom Voice Cloning, Recording & Edit Modal for Chat UI (extracted from chat.js)

// ── Custom Voice Management for Chat UI ──────────────────────────────────

const _CHAT_CV_PROVIDERS = new Set(['kokoro', 'elevenlabs', 'coqui', 'supertonic', 'pixazo', 'fishaudio']);
let _chatCvAudioMode = 'upload';
let _chatCvRecordedBlob = null;
let _chatCvMediaRecorder = null;
let _chatCvRecordStream = null;
let _chatCvRecordChunks = [];
let _chatCvRecordTimer = null;
let _chatCvRecordStartTime = 0;
let _chatCvRecordAnalyser = null;
let _chatCvRecordLevelRAF = null;
let _chatCvPlaybackAudio = null;
const _CHAT_CV_MAX_SECS = 12;

// Show/hide custom voice buttons (modal, empty-state, and Configure agent forms)
function updateChatVoiceButtons(context) {
    const providerEl = getChatVoiceProviderEl(context);
    const voiceEl = getChatVoiceModelEl(context);
    const meta = getChatVoiceContextMeta(context);
    const prefix = meta ? meta.prefix : context;
    const customBtn = document.getElementById(prefix + 'CustomVoiceBtn');
    const deleteBtn = document.getElementById(prefix + 'DeleteVoiceBtn');
    const editBtn = document.getElementById(prefix + 'EditVoiceBtn');
    if (!providerEl || !voiceEl) return;

    const provider = providerEl.value;
    const selected = voiceEl.selectedOptions && voiceEl.selectedOptions[0];
    const supportsCustom = _CHAT_CV_PROVIDERS.has(provider);
    const isCustomVoice = selected && selected.dataset.custom === '1';
    const dbId = selected && (selected.dataset.customVoiceId || (/^custom_\d+$/.test(selected.value || '') ? selected.value.split('_')[1] : ''));

    if (customBtn) customBtn.style.display = supportsCustom ? '' : 'none';
    if (deleteBtn) deleteBtn.style.display = isCustomVoice ? '' : 'none';
    if (editBtn) editBtn.style.display = dbId ? '' : 'none';
}

(function() {
    ['emptyState', 'modal', 'chatConfig'].forEach((context) => {
        const meta = getChatVoiceContextMeta(context);
        if (!meta) return;
        const providerEl = document.getElementById(meta.providerId);
        const modelEl = document.getElementById(meta.modelId);
        if (providerEl) providerEl.addEventListener('change', () => updateChatVoiceButtons(context));
        if (modelEl) modelEl.addEventListener('change', () => updateChatVoiceButtons(context));
    });

    const origLoadES = window.loadEmptyStateVoiceModels;
    if (origLoadES) {
        window.loadEmptyStateVoiceModels = async function(p) {
            await origLoadES.call(this, p);
            updateChatVoiceButtons('emptyState');
        };
    }
    const origLoadM = window.loadVoiceModels;
    if (origLoadM) {
        window.loadVoiceModels = async function(p) {
            await origLoadM.call(this, p);
            updateChatVoiceButtons('modal');
        };
    }

    setTimeout(() => {
        updateChatVoiceButtons('emptyState');
        updateChatVoiceButtons('modal');
        updateChatVoiceButtons('chatConfig');
    }, 500);
})();

// ── Open / Close / Submit Custom Voice Modal ──

function openChatCustomVoiceModal(context) {
    const providerEl = getChatVoiceProviderEl(context);
    const provider = providerEl ? providerEl.value : 'kokoro';
    if (!_CHAT_CV_PROVIDERS.has(provider)) return;

    document.getElementById('chatCv_provider').value = provider;
    document.getElementById('chatCv_context').value = context;
    const providerLabels = { fishaudio: 'Fish Audio', elevenlabs: 'ElevenLabs', pixazo: 'Pixazo', coqui: 'Coqui', supertonic: 'Supertonic', kokoro: 'Kokoro' };
    document.getElementById('chatCv_providerLabel').textContent = providerLabels[provider] || (provider.charAt(0).toUpperCase() + provider.slice(1));
    document.getElementById('chatCv_name').value = '';
    document.getElementById('chatCv_personality').value = '';
    const promptEl = document.getElementById('chatCv_prompt');
    if (promptEl) promptEl.value = '';
    const transcribingEl = document.getElementById('chatCv_transcribing');
    if (transcribingEl) transcribingEl.classList.add('hidden');
    document.getElementById('chatCv_error').classList.add('hidden');
    document.getElementById('chatCv_form').classList.remove('hidden');
    document.getElementById('chatCv_processing').classList.add('hidden');
    document.getElementById('chatCv_submitBtn').disabled = true;
    setChatCvGender('female');
    setChatCvAudioMode('upload');
    _chatCvRecordedBlob = null;

    // Show/hide gender row (only for kokoro)
    document.getElementById('chatCv_genderRow').style.display = (provider === 'kokoro') ? '' : 'none';
    const audioInput = document.getElementById('chatCv_audio');
    const help = document.getElementById('chatCv_uploadHelp');
    const recordBtn = document.getElementById('chatCv_mode_record');
    if (provider === 'supertonic') {
        audioInput.accept = '.json';
        audioInput.multiple = false;
        if (help) help.textContent = 'Upload a Supertonic Voice Builder .json voice style file.';
        if (recordBtn) recordBtn.classList.add('hidden');
    } else {
        audioInput.accept = '.wav,.mp3,.m4a,.ogg,.flac,.webm';
        audioInput.multiple = true;
        if (help) help.textContent = 'Upload audio clips of the voice to clone';
        if (recordBtn) recordBtn.classList.remove('hidden');
    }

    const modal = document.getElementById('chatCustomVoiceModal');
    modal.classList.remove('hidden');
    modal.classList.add('flex');
    document.getElementById('chatCv_name').focus();

    audioInput.onchange = function() {
        document.getElementById('chatCv_submitBtn').disabled = !(this.files && this.files.length > 0);
        if (provider !== 'supertonic' && this.files && this.files.length > 0) {
            _autoTranscribeChatCustomVoice(this.files[0], provider);
        }
    };
}

function closeChatCustomVoiceModal() {
    _cleanupChatCvRecording();
    _chatCvRecordedBlob = null;
    const modal = document.getElementById('chatCustomVoiceModal');
    modal.classList.add('hidden');
    modal.classList.remove('flex');
}

function setChatCvGender(gender) {
    document.getElementById('chatCv_gender').value = gender;
    const f = document.getElementById('chatCv_genderFemale');
    const m = document.getElementById('chatCv_genderMale');
    const active = 'px-4 py-1.5 text-sm rounded transition-colors bg-[#10a37f] text-white';
    const inactive = 'px-4 py-1.5 text-sm rounded transition-colors text-gray-400 hover:text-white';
    f.className = gender === 'female' ? active : inactive;
    m.className = gender === 'male' ? active : inactive;
}

function setChatCvAudioMode(mode) {
    _chatCvAudioMode = mode;
    const active = 'px-4 py-1.5 text-sm rounded transition-colors bg-[#10a37f] text-white';
    const inactive = 'px-4 py-1.5 text-sm rounded transition-colors text-gray-400 hover:text-white';
    document.getElementById('chatCv_mode_upload').className = mode === 'upload' ? active : inactive;
    document.getElementById('chatCv_mode_record').className = mode === 'record' ? active : inactive;
    document.getElementById('chatCv_uploadPanel').classList.toggle('hidden', mode !== 'upload');
    document.getElementById('chatCv_recordPanel').classList.toggle('hidden', mode !== 'record');
    if (mode === 'record') { _resetChatCvRecUI(); } else { _cleanupChatCvRecording(); }
    _updateChatCvSubmit();
}

function _updateChatCvSubmit() {
    const btn = document.getElementById('chatCv_submitBtn');
    if (_chatCvAudioMode === 'record') {
        btn.disabled = !_chatCvRecordedBlob;
    } else {
        const inp = document.getElementById('chatCv_audio');
        btn.disabled = !(inp.files && inp.files.length > 0);
    }
}

function _autoTranscribeChatCustomVoice(file, provider) {
    const indicator = document.getElementById('chatCv_transcribing');
    const promptEl = document.getElementById('chatCv_prompt');
    if (indicator) indicator.classList.remove('hidden');
    if (promptEl) promptEl.value = '';

    const fd = new FormData();
    fd.append('audio', file);
    fd.append('provider', provider || '');

    fetch('/api/custom-voices/transcribe', { method: 'POST', body: fd })
        .then(r => r.json().then(data => ({ ok: r.ok, data })))
        .then(({ ok, data }) => {
            if (indicator) indicator.classList.add('hidden');
            if (ok && data.transcript && promptEl) {
                promptEl.value = data.transcript;
            }
        })
        .catch(() => {
            if (indicator) indicator.classList.add('hidden');
        });
}

function submitChatCustomVoice(e) {
    e.preventDefault();
    const errEl = document.getElementById('chatCv_error');
    errEl.classList.add('hidden');

    const name = document.getElementById('chatCv_name').value.trim();
    const provider = document.getElementById('chatCv_provider').value;
    const context = document.getElementById('chatCv_context').value;
    const audioInput = document.getElementById('chatCv_audio');
    const isRecord = _chatCvAudioMode === 'record';

    if (!name) { errEl.textContent = 'Name is required'; errEl.classList.remove('hidden'); return false; }
    if (provider === 'supertonic' && isRecord) { errEl.textContent = 'Supertonic custom voices require a Voice Builder .json file'; errEl.classList.remove('hidden'); return false; }
    if (isRecord && !_chatCvRecordedBlob) { errEl.textContent = 'Please record a voice sample'; errEl.classList.remove('hidden'); return false; }
    if (!isRecord && (!audioInput.files || audioInput.files.length === 0)) { errEl.textContent = 'Audio file required'; errEl.classList.remove('hidden'); return false; }
    if (provider === 'supertonic' && !Array.from(audioInput.files).some(f => f.name.toLowerCase().endsWith('.json'))) {
        errEl.textContent = 'Supertonic custom voices require a Voice Builder .json file';
        errEl.classList.remove('hidden');
        return false;
    }

    const fd = new FormData();
    fd.append('name', name);
    fd.append('provider', provider);
    fd.append('system_prompt', (document.getElementById('chatCv_prompt')?.value || '').trim());
    fd.append('personality', document.getElementById('chatCv_personality').value.trim());
    fd.append('gender', document.getElementById('chatCv_gender').value || 'female');

    if (isRecord && _chatCvRecordedBlob) {
        const ext = (_chatCvRecordedBlob.type || '').includes('webm') ? 'webm' : 'ogg';
        fd.append('audio_0', _chatCvRecordedBlob, 'recording.' + ext);
    } else {
        for (let i = 0; i < audioInput.files.length; i++) fd.append('audio_' + i, audioInput.files[i]);
    }

    document.getElementById('chatCv_submitBtn').disabled = true;
    document.getElementById('chatCv_form').classList.add('hidden');
    document.getElementById('chatCv_processing').classList.remove('hidden');

    fetch('/api/custom-voices', { method: 'POST', body: fd })
        .then(r => r.json().then(data => ({ ok: r.ok, data })))
        .then(({ ok, data }) => {
            if (!ok) {
                document.getElementById('chatCv_form').classList.remove('hidden');
                document.getElementById('chatCv_processing').classList.add('hidden');
                document.getElementById('chatCv_submitBtn').disabled = false;
                errEl.textContent = data.error || 'Failed';
                errEl.classList.remove('hidden');
                return;
            }
            _pollChatCv(data.id, context, provider);
        })
        .catch(err => {
            document.getElementById('chatCv_form').classList.remove('hidden');
            document.getElementById('chatCv_processing').classList.add('hidden');
            document.getElementById('chatCv_submitBtn').disabled = false;
            errEl.textContent = 'Network error: ' + err.message;
            errEl.classList.remove('hidden');
        });
    return false;
}

function _pollChatCv(voiceId, context, provider) {
    const interval = setInterval(async () => {
        try {
            const r = await fetch('/api/custom-voices/' + voiceId + '/status');
            const data = await r.json();
            if (data.status === 'ready') {
                clearInterval(interval);
                closeChatCustomVoiceModal();
                invalidateTTSProvidersCache();
                const voiceSelect = getChatVoiceModelEl(context);
                await reloadChatVoiceModels(context, provider);
                if (voiceSelect) {
                    const newId = 'custom_' + voiceId;
                    const opt = Array.from(voiceSelect.options).find(o => o.value === newId);
                    if (opt) voiceSelect.value = newId;
                }
                updateChatVoiceButtons(context);
            } else if (data.status === 'failed') {
                clearInterval(interval);
                document.getElementById('chatCv_processing').classList.add('hidden');
                document.getElementById('chatCv_form').classList.remove('hidden');
                const errEl = document.getElementById('chatCv_error');
                errEl.textContent = data.error_message || 'Voice cloning failed';
                errEl.classList.remove('hidden');
            }
        } catch (e) { /* keep polling */ }
    }, 1500);
}

// ── Delete / Edit Custom Voice ──

async function deleteChatCustomVoice(context) {
    const voiceEl = getChatVoiceModelEl(context);
    const providerEl = getChatVoiceProviderEl(context);
    if (!voiceEl || !providerEl) return;
    const voiceId = voiceEl.value;
    const selected = voiceEl.selectedOptions && voiceEl.selectedOptions[0];
    const selectedIsCustom = selected && (selected.dataset.custom === '1' || (voiceId || '').startsWith('custom_'));
    if (!selectedIsCustom) {
        alert('Select a custom voice before deleting.');
        return;
    }
    const dbId = selected.dataset.customVoiceId || (voiceId && voiceId.startsWith('custom_') ? voiceId.split('_')[1] : '');
    const providerVoiceId = selected.dataset.providerVoiceId || voiceId;
    const voiceName = voiceEl.options[voiceEl.selectedIndex]?.text || voiceId;
    const confirmed = await window.DecisionsAPI.confirm({
        title: "Delete custom voice",
        message: 'Delete custom voice "' + voiceName + '"? This cannot be undone.',
        confirmLabel: "Delete",
        danger: true,
    });
    if (!confirmed) return;

    try {
        const url = dbId
            ? '/api/custom-voices/' + encodeURIComponent(dbId)
            : (providerEl.value === 'fishaudio'
                ? '/api/fishaudio-voices/' + encodeURIComponent(providerVoiceId)
                : '/api/elevenlabs-voices/' + encodeURIComponent(providerVoiceId));
        const r = await fetch(url, { method: 'DELETE' });
        if (!r.ok) {
            const data = await r.json().catch(() => ({}));
            throw new Error(data.error || data.detail || 'Delete failed');
        }
        const provider = providerEl.value;
        invalidateTTSProvidersCache();
        await reloadChatVoiceModels(context, provider);
        updateChatVoiceButtons(context);
    } catch (e) {
        console.error('Delete failed:', e);
        alert('Delete failed: ' + (e.message || 'Please try again.'));
    }
}

async function editChatCustomVoice(context) {
    const voiceEl = getChatVoiceModelEl(context);
    if (!voiceEl) return;
    const voiceId = voiceEl.value;
    const selected = voiceEl.selectedOptions && voiceEl.selectedOptions[0];
    if (!selected || selected.dataset.custom !== '1') return;
    const providerVoiceId = selected.dataset.providerVoiceId || voiceId;
    let dbId = selected.dataset.customVoiceId || (voiceId && voiceId.startsWith('custom_') ? voiceId.split('_')[1] : '');
    const voiceName = (selected.textContent || voiceId).replace(/^⭐\s*/, '');
    let personality = '';

    try {
        const r = await fetch('/api/custom-voices?provider=' + encodeURIComponent(getChatVoiceProviderEl(context)?.value || ''));
        const voices = await r.json();
        const cv = (Array.isArray(voices) ? voices : []).find(v =>
            (dbId && String(v.id) === String(dbId)) ||
            v.provider_voice_id === voiceId ||
            v.provider_voice_id === providerVoiceId ||
            'custom_' + v.id === voiceId
        );
        if (cv) {
            dbId = String(cv.id);
            personality = cv.personality || '';
        }
    } catch (e) { /* still open if we already have a db id */ }

    if (!dbId) return;

    document.getElementById('chatEditVoicePersonality').value = personality;
    document.getElementById('chatEditVoiceId').value = dbId;
    document.getElementById('chatEditVoiceName').textContent = voiceName;
    document.getElementById('chatEditVoiceError').classList.add('hidden');
    const modal = document.getElementById('chatEditVoiceModal');
    modal.classList.remove('hidden');
    modal.classList.add('flex');
}
window.editChatCustomVoice = editChatCustomVoice;

function closeChatEditVoiceModal() {
    const modal = document.getElementById('chatEditVoiceModal');
    modal.classList.add('hidden');
    modal.classList.remove('flex');
}

async function submitChatEditVoice(e) {
    e.preventDefault();
    const voiceId = document.getElementById('chatEditVoiceId').value;
    const personality = document.getElementById('chatEditVoicePersonality').value.trim();
    const errEl = document.getElementById('chatEditVoiceError');
    errEl.classList.add('hidden');
    try {
        const r = await fetch('/api/custom-voices/' + voiceId, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ personality })
        });
        if (!r.ok) throw new Error((await r.json()).error || 'Failed');
        closeChatEditVoiceModal();
    } catch (err) {
        errEl.textContent = err.message;
        errEl.classList.remove('hidden');
    }
    return false;
}

// ── Recording Logic (mirrors general.js) ──

function _resetChatCvRecUI() {
    document.getElementById('chatCv_recReady').classList.remove('hidden');
    document.getElementById('chatCv_recActive').classList.add('hidden');
    document.getElementById('chatCv_recDone').classList.add('hidden');
}

function _cleanupChatCvRecording() {
    if (_chatCvMediaRecorder && _chatCvMediaRecorder.state !== 'inactive') _chatCvMediaRecorder.stop();
    if (_chatCvRecordStream) { _chatCvRecordStream.getTracks().forEach(t => t.stop()); _chatCvRecordStream = null; }
    if (_chatCvRecordTimer) { clearInterval(_chatCvRecordTimer); _chatCvRecordTimer = null; }
    if (_chatCvRecordLevelRAF) { cancelAnimationFrame(_chatCvRecordLevelRAF); _chatCvRecordLevelRAF = null; }
    if (_chatCvPlaybackAudio) { _chatCvPlaybackAudio.pause(); _chatCvPlaybackAudio = null; }
    _chatCvMediaRecorder = null;
    _chatCvRecordChunks = [];
    _chatCvRecordAnalyser = null;
}

async function startChatCvRecording() {
    try {
        _cleanupChatCvRecording();
        _chatCvRecordedBlob = null;
        _chatCvRecordChunks = [];
        _chatCvRecordStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        const ctx = new AudioContext();
        const src = ctx.createMediaStreamSource(_chatCvRecordStream);
        _chatCvRecordAnalyser = ctx.createAnalyser();
        _chatCvRecordAnalyser.fftSize = 256;
        src.connect(_chatCvRecordAnalyser);

        const mime = MediaRecorder.isTypeSupported('audio/webm;codecs=opus') ? 'audio/webm;codecs=opus' : '';
        _chatCvMediaRecorder = mime ? new MediaRecorder(_chatCvRecordStream, { mimeType: mime }) : new MediaRecorder(_chatCvRecordStream);
        _chatCvMediaRecorder.ondataavailable = e => { if (e.data.size > 0) _chatCvRecordChunks.push(e.data); };
        _chatCvMediaRecorder.onstop = () => {
            _chatCvRecordedBlob = new Blob(_chatCvRecordChunks, { type: _chatCvMediaRecorder.mimeType || 'audio/webm' });
            if (_chatCvRecordStream) { _chatCvRecordStream.getTracks().forEach(t => t.stop()); _chatCvRecordStream = null; }
            document.getElementById('chatCv_recActive').classList.add('hidden');
            document.getElementById('chatCv_recDone').classList.remove('hidden');
            document.getElementById('chatCv_recDuration').textContent = ((Date.now() - _chatCvRecordStartTime) / 1000).toFixed(1) + 's';
            _updateChatCvSubmit();
        };
        _chatCvMediaRecorder.start(250);
        _chatCvRecordStartTime = Date.now();
        document.getElementById('chatCv_recReady').classList.add('hidden');
        document.getElementById('chatCv_recActive').classList.remove('hidden');
        document.getElementById('chatCv_recDone').classList.add('hidden');
        _chatCvRecordTimer = setInterval(() => {
            const s = Math.floor((Date.now() - _chatCvRecordStartTime) / 1000);
            document.getElementById('chatCv_recTimer').textContent = Math.floor(s / 60) + ':' + String(s % 60).padStart(2, '0');
            if ((Date.now() - _chatCvRecordStartTime) / 1000 >= _CHAT_CV_MAX_SECS) stopChatCvRecording();
        }, 250);
        _animateChatCvLevel();
    } catch (err) {
        const errEl = document.getElementById('chatCv_error');
        errEl.textContent = 'Microphone access denied: ' + err.message;
        errEl.classList.remove('hidden');
    }
}

function _animateChatCvLevel() {
    if (!_chatCvRecordAnalyser) return;
    const data = new Uint8Array(_chatCvRecordAnalyser.frequencyBinCount);
    _chatCvRecordAnalyser.getByteFrequencyData(data);
    const avg = data.reduce((a, b) => a + b, 0) / data.length;
    const el = document.getElementById('chatCv_recLevel');
    if (el) el.style.width = Math.min(100, (avg / 128) * 100) + '%';
    _chatCvRecordLevelRAF = requestAnimationFrame(_animateChatCvLevel);
}

function stopChatCvRecording() {
    if (_chatCvRecordTimer) { clearInterval(_chatCvRecordTimer); _chatCvRecordTimer = null; }
    if (_chatCvRecordLevelRAF) { cancelAnimationFrame(_chatCvRecordLevelRAF); _chatCvRecordLevelRAF = null; }
    if (_chatCvMediaRecorder && _chatCvMediaRecorder.state !== 'inactive') _chatCvMediaRecorder.stop();
}

function playChatCvRecording() {
    if (!_chatCvRecordedBlob) return;
    if (_chatCvPlaybackAudio) { _chatCvPlaybackAudio.pause(); _chatCvPlaybackAudio = null; document.getElementById('chatCv_recPlayBtn').textContent = '▶ Play'; return; }
    _chatCvPlaybackAudio = new Audio(URL.createObjectURL(_chatCvRecordedBlob));
    document.getElementById('chatCv_recPlayBtn').textContent = '⏹ Stop';
    _chatCvPlaybackAudio.onended = () => { _chatCvPlaybackAudio = null; document.getElementById('chatCv_recPlayBtn').textContent = '▶ Play'; };
    _chatCvPlaybackAudio.play();
}

function retakeChatCvRecording() {
    _cleanupChatCvRecording();
    _chatCvRecordedBlob = null;
    _resetChatCvRecUI();
    _updateChatCvSubmit();
}

