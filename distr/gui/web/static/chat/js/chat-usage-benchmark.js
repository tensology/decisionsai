// Header LLM/Voice Usage Status & Benchmark Modal for Chat UI (extracted from chat.js)

function headerUsageProviderId(value) {
    return String(value || '').trim().toLowerCase().replace(/\s*\(.*?\)\s*/g, '').replace(/\s+/g, '');
}

function formatHeaderNumber(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return '—';
    return Math.round(n).toLocaleString();
}

function formatHeaderUnixDate(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n <= 0) return '—';
    return new Date(n * 1000).toLocaleString();
}

function setVoiceUsageHidden(hidden) {
    if (voiceUsageMeter) voiceUsageMeter.hidden = Boolean(hidden);
}

function renderVoiceUsageStatus(status) {
    if (!voiceUsageMeter || !voiceUsageFill || !voiceUsageText) return;
    if (!status) {
        setVoiceUsageHidden(true);
        return;
    }
    setVoiceUsageHidden(false);
    const available = Boolean(status.available);
    const percent = available ? Math.max(0, Math.min(100, Number(status.percent_used || 0))) : 0;
    voiceUsageMeter.style.setProperty('--voice-usage-percent', `${percent}%`);
    voiceUsageMeter.classList.toggle('is-warn', available && percent >= 80);
    voiceUsageMeter.classList.toggle('is-error', !available || percent >= 95);
    voiceUsageText.textContent = available ? `${percent}%` : '—';

    const lines = available ? [
        'ElevenLabs usage',
        `Status: ${status.status || '—'}`,
        `Tier: ${status.tier || '—'}`,
        `Used: ${formatHeaderNumber(status.used)} characters`,
        `Limit: ${formatHeaderNumber(status.limit)} characters`,
        `Remaining: ${formatHeaderNumber(status.remaining)} characters`,
        `Billing period: ${status.billing_period || '—'}`,
        `Refresh period: ${status.character_refresh_period || '—'}`,
        `Next reset: ${formatHeaderUnixDate(status.next_reset_unix)}`,
        `Credit extension: ${status.max_credit_limit_extension ?? '—'}`,
        `Current overage: ${JSON.stringify(status.current_overage || {})}`
    ] : [
        'ElevenLabs usage',
        status.error || 'Usage unavailable.'
    ];
    voiceUsageMeter.setAttribute('data-tooltip', lines.join('\n'));
}

function contextTooltipText(stats) {
    const estimated = Number((stats || {}).estimated_tokens || 0);
    const percent = Math.max(0, Math.min(100, Number((stats || {}).percent_used || 0)));
    const base = `${percent}% context used (${estimated}/${(stats || {}).context_window || 'unknown'} token limit)`;
    return _llmUsageTooltip ? `${base}\n\n${_llmUsageTooltip}` : base;
}

function renderLlmUsageStatus(status) {
    if (!status) {
        _llmUsageTooltip = '';
        return;
    }
    if (!status.available) {
        _llmUsageTooltip = `OpenAI billing\n${status.error || 'Usage unavailable.'}`;
        return;
    }
    const cost = Number(status.period_cost || 0);
    const currency = (status.currency || 'usd').toUpperCase();
    _llmUsageTooltip = [
        'OpenAI billing',
        `Current period cost: ${currency} ${cost.toFixed(4)}`,
        `Period start: ${formatHeaderUnixDate(status.period_start_unix)}`,
        `Period end: ${formatHeaderUnixDate(status.period_end_unix)}`,
        status.note || ''
    ].filter(Boolean).join('\n');
}

async function refreshHeaderUsageStatus(settings) {
    const voiceProvider = headerUsageProviderId(settings && settings.voice_provider);
    const llmProvider = headerUsageProviderId(settings && settings.provider);
    const wantsVoice = voiceProvider === 'elevenlabs';
    const wantsLlm = llmProvider === 'openai';
    if (!wantsVoice) renderVoiceUsageStatus(null);
    if (!wantsLlm) {
        _llmUsageTooltip = '';
        if (currentChatSettings && currentChatSettings.context_stats) updateContextRing(currentChatSettings.context_stats);
    }
    if (!wantsVoice && !wantsLlm) return;

    const cacheKey = `${voiceProvider}|${llmProvider}`;
    const now = Date.now();
    if (_headerUsageCacheKey === cacheKey && now - _headerUsageFetchedAt < 60000) return;
    _headerUsageCacheKey = cacheKey;
    _headerUsageFetchedAt = now;

    try {
        const qs = new URLSearchParams({
            voice_provider: wantsVoice ? voiceProvider : '',
            llm_provider: wantsLlm ? llmProvider : ''
        });
        const response = await fetch(`${API_BASE}/agent-conversations/usage-status?${qs.toString()}`);
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const data = await response.json();
        if (wantsVoice) renderVoiceUsageStatus(data.voice);
        if (wantsLlm) renderLlmUsageStatus(data.llm);
        if (currentChatSettings && currentChatSettings.context_stats) updateContextRing(currentChatSettings.context_stats);
    } catch (error) {
        console.warn('Header usage status failed:', error);
        if (wantsVoice) renderVoiceUsageStatus({ available: false, error: 'Usage unavailable.' });
        if (wantsLlm) renderLlmUsageStatus({ available: false, error: 'Billing usage unavailable.' });
    }
}

function getCurrentConversationalBenchmarkContext() {
    const provider = (currentChatSettings && currentChatSettings.provider) ? currentChatSettings.provider : '';
    const model = (currentChatSettings && currentChatSettings.model_name) ? currentChatSettings.model_name : '';
    return {
        provider: provider || '',
        model: model || ''
    };
}

function openChatBenchmarkInfoModal() {
    const context = getCurrentConversationalBenchmarkContext();
    if (window.DecisionsBenchmark && typeof window.DecisionsBenchmark.open === 'function') {
        window.DecisionsBenchmark.open('conversational', {
            provider: context.provider,
            model: context.model,
            compareProvider: context.provider,
            compareModel: context.model
        });
    }
}

