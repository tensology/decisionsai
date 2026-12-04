// Browser TTS Audio Player bar for Chat UI (extracted from chat.js)

function formatTime(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0) return '0:00';
    const m = Math.floor(seconds / 60);
    const s = Math.floor(seconds % 60);
    return `${m}:${s.toString().padStart(2, '0')}`;
}

function initTTSPlayer() {
    if (!ttsPlayerAudio || !ttsPlayerCard) return;
    const audio = ttsPlayerAudio;

    function updateTimeDisplay() {
        const current = audio.currentTime;
        const duration = Number.isFinite(audio.duration) ? audio.duration : 0;
        if (ttsPlayerTime) ttsPlayerTime.textContent = `${formatTime(current)} / ${formatTime(duration)}`;
        if (ttsPlayerSeek) {
            const pct = duration > 0 ? (current / duration) * 100 : 0;
            ttsPlayerSeek.value = String(pct);
        }
    }

    function showPlayPause(playing) {
        if (ttsPlayerPlay) ttsPlayerPlay.style.display = playing ? 'none' : 'flex';
        if (ttsPlayerPause) ttsPlayerPause.style.display = playing ? 'flex' : 'none';
    }

    audio.addEventListener('loadedmetadata', () => {
        updateTimeDisplay();
        if (ttsPlayerSeek) ttsPlayerSeek.max = 100;
    });
    audio.addEventListener('timeupdate', updateTimeDisplay);
    audio.addEventListener('play', () => showPlayPause(!audio.paused));
    audio.addEventListener('pause', () => showPlayPause(!audio.paused));
    audio.addEventListener('ended', () => {
        showPlayPause(false);
        audio.currentTime = 0;
        updateTimeDisplay();
    });
    audio.addEventListener('error', () => showPlayPause(false));

    if (ttsPlayerPlay) {
        ttsPlayerPlay.addEventListener('click', () => {
            if (!audio.src) return;
            audio.playbackRate = ttsPlayerSpeed ? parseFloat(ttsPlayerSpeed.value) : 1;
            audio.play().catch(() => {});
        });
    }
    if (ttsPlayerPause) {
        ttsPlayerPause.addEventListener('click', () => {
            audio.pause();
            showPlayPause(false);
        });
    }
    if (ttsPlayerStop) {
        ttsPlayerStop.addEventListener('click', () => {
            ttsPlaybackRequest?.abort();
            audio.pause();
            audio.currentTime = 0;
            showPlayPause(false);
            updateTimeDisplay();
        });
    }
    if (ttsPlayerSeek) {
        ttsPlayerSeek.addEventListener('input', () => {
            const pct = parseFloat(ttsPlayerSeek.value);
            const duration = Number.isFinite(audio.duration) ? audio.duration : 0;
            audio.currentTime = (pct / 100) * duration;
        });
    }
    if (ttsPlayerSpeed) {
        ttsPlayerSpeed.addEventListener('change', () => {
            audio.playbackRate = parseFloat(ttsPlayerSpeed.value);
        });
    }
    if (ttsPlayerDownload) {
        ttsPlayerDownload.addEventListener('click', () => {
            if (!ttsPlayerBlob) return;
            const a = document.createElement('a');
            a.href = URL.createObjectURL(ttsPlayerBlob);
            a.download = ttsPlayerDownloadFilename;
            a.click();
            URL.revokeObjectURL(a.href);
        });
    }
    if (ttsPlayerClose) {
        ttsPlayerClose.addEventListener('click', () => {
            const trigger = ttsPlaybackButton;
            closeTTSPlayer();
            if (trigger?.isConnected) trigger.focus({ preventScroll: true });
        });
    }
}

function getTTSDownloadFilename() {
    const now = new Date();
    const y = now.getFullYear();
    const m = String(now.getMonth() + 1).padStart(2, '0');
    const d = String(now.getDate()).padStart(2, '0');
    const h = String(now.getHours()).padStart(2, '0');
    const min = String(now.getMinutes()).padStart(2, '0');
    const s = String(now.getSeconds()).padStart(2, '0');
    return `tts_${y}${m}${d}${h}${min}${s}.mp3`;
}

function closeTTSPlayer() {
    ttsPlaybackRequest?.abort();
    ttsPlaybackRequest = null;
    ttsPlaybackButton = null;
    if (ttsPlayerCard) ttsPlayerCard.hidden = true;
    if (ttsPlayerAudio?.hasAttribute('src')) {
        ttsPlayerAudio.pause();
        ttsPlayerAudio.removeAttribute('src');
        ttsPlayerAudio.load();
    }
    if (ttsPlayerObjectURL) URL.revokeObjectURL(ttsPlayerObjectURL);
    ttsPlayerObjectURL = null;
    ttsPlayerBlob = null;
}

/** Show the audio player and start playback. */
function loadTTSIntoPlayer(blob) {
    if (!ttsPlayerCard || !ttsPlayerAudio) return;
    if (ttsPlayerObjectURL) {
        ttsPlayerAudio.pause();
        URL.revokeObjectURL(ttsPlayerObjectURL);
    }
    ttsPlayerBlob = blob;
    ttsPlayerDownloadFilename = getTTSDownloadFilename();
    ttsPlayerObjectURL = URL.createObjectURL(blob);
    ttsPlayerAudio.src = ttsPlayerObjectURL;
    ttsPlayerAudio.playbackRate = ttsPlayerSpeed ? parseFloat(ttsPlayerSpeed.value) : 1;
    if (ttsPlayerPlay) ttsPlayerPlay.style.display = 'flex';
    if (ttsPlayerPause) ttsPlayerPause.style.display = 'none';
    ttsPlayerTime.textContent = '0:00 / 0:00';
    ttsPlayerSeek.value = '0';
    ttsPlayerCard.hidden = false;
    ttsPlayerCard.focus({ preventScroll: true });
    ttsPlayerAudio.play().catch(() => {});
}

/** Generate browser playback for the selected message. */
async function playTTS(button) {
    const messageEl = button.closest('.message');
    const textEl = messageEl ? messageEl.querySelector('.message-text') : null;
    const text = textEl ? textEl.textContent.trim() : '';
    if (!text) return;
    ttsPlaybackRequest?.abort();
    const request = new AbortController();
    ttsPlaybackRequest = request;
    const chatId = currentChatId;
    const originalLabel = button.textContent;
    button.textContent = '…';
    button.disabled = true;
    try {
        const payload = { text, speed: 1.0, format: 'mp3' };
        if (chatId != null) payload.chat_id = chatId;
        const response = await fetch(`${API_BASE}/agent-conversations/tts/generate`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
            signal: request.signal
        });
        if (!response.ok) {
            const err = await response.json().catch(() => ({}));
            throw new Error(err.detail || err.error || response.statusText);
        }
        const blob = await response.blob();
        if (request.signal.aborted || currentChatId !== chatId) return;
        ttsPlaybackButton = button;
        loadTTSIntoPlayer(blob);
    } catch (e) {
        if (request.signal.aborted || currentChatId !== chatId) return;
        console.error('TTS error:', e);
        alert('Could not generate TTS: ' + (e.message || 'Please try again.'));
    } finally {
        if (ttsPlaybackRequest === request) ttsPlaybackRequest = null;
        button.textContent = originalLabel;
        button.disabled = false;
    }
}
