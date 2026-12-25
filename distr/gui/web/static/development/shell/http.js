export function escapeHtml(value) {
    return String(value == null ? '' : value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#039;');
}

export function safeArtifactUri(value) {
    const uri = String(value || '').trim();
    if (/^https?:\/\//i.test(uri) || /^\/(?:api|static)\//.test(uri) || /^data:image\/(?:png|jpeg|webp|gif);base64,/i.test(uri)) return uri;
    return '';
}

export function apiErrorText(value) {
    if (typeof value === 'string') return value;
    if (Array.isArray(value)) return value.map(apiErrorText).filter(Boolean).join('; ');
    if (value && typeof value === 'object') {
        const location = Array.isArray(value.loc) ? value.loc.slice(1).join('.') : '';
        const message = apiErrorText(value.msg || value.message || value.detail);
        if (message) return location ? `${location}: ${message}` : message;
        try {
            return JSON.stringify(value);
        } catch (_) {
            return 'Request failed.';
        }
    }
    return value == null ? '' : String(value);
}

export function createApiClient({ token }) {
    // Coalesce identical in-flight GET reads (poll bursts, Overview + panel refresh).
    const inFlightGet = new Map();

    async function api(path, options) {
        const config = Object.assign({}, options || {});
        config.headers = Object.assign({}, config.headers || {});
        if (token) config.headers['X-DecisionsAI-Internal-Token'] = token;
        if (config.body && typeof config.body !== 'string' && !(config.body instanceof FormData)) {
            config.headers['Content-Type'] = 'application/json';
            config.body = JSON.stringify(config.body);
        }
        const method = String(config.method || 'GET').toUpperCase();
        const url = path.startsWith('/api') ? path : `/api${path}`;
        const dedupeKey = method === 'GET' && !config.signal && config.dedupe !== false ? url : '';
        if (dedupeKey && inFlightGet.has(dedupeKey)) return inFlightGet.get(dedupeKey);
        const request = (async () => {
            const response = await fetch(url, config);
            const text = await response.text();
            let data = {};
            if (text) {
                try {
                    data = JSON.parse(text);
                } catch (_) {
                    data = { detail: text };
                }
            }
            if (!response.ok) {
                const error = new Error(apiErrorText(data.detail) || apiErrorText(data.error) || apiErrorText(data.message) || `Request failed (${response.status})`);
                error.status = response.status;
                error.data = data;
                throw error;
            }
            return data;
        })();
        if (dedupeKey) {
            inFlightGet.set(dedupeKey, request);
            request.finally(() => { if (inFlightGet.get(dedupeKey) === request) inFlightGet.delete(dedupeKey); }).catch(() => {});
        }
        return request;
    }

    async function terminalActionApi(path, options, timeoutMs) {
        const controller = new AbortController();
        const timeout = window.setTimeout(() => controller.abort(), timeoutMs || 8000);
        try {
            return await api(path, Object.assign({}, options || {}, { signal: controller.signal }));
        } catch (error) {
            if (error?.name === 'AbortError') {
                throw new Error('The terminal action timed out. Its status has been refreshed.');
            }
            throw error;
        } finally {
            window.clearTimeout(timeout);
        }
    }

    return { api, terminalActionApi };
}

export function createToastController(el) {
    function toast(message, type) {
        const node = el('studio-toast');
        node.textContent = message;
        node.className = `studio-toast${type === 'error' ? ' error' : type === 'success' ? ' success' : ''}`;
        window.clearTimeout(toast.timer);
        toast.timer = window.setTimeout(() => node.classList.add('hidden'), 3200);
    }

    async function confirmAction(options) {
        if (!window.DecisionsAPI || typeof window.DecisionsAPI.confirm !== 'function') {
            toast('Confirmation controls are unavailable. Nothing was changed.', 'error');
            return false;
        }
        return window.DecisionsAPI.confirm(options);
    }

    return { toast, confirmAction };
}
