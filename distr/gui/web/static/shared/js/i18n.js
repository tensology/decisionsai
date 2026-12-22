/* DecisionsAI Web UI Internationalization & Preferences runtime.
 * Supports en, es, fr, ar (with automatic RTL flipping, CLDR pluralization,
 * content-hashed namespace bundle caching, Intl formatters, and live SSE sync).
 */
(function () {
  const CACHE_PREFIX = 'decisions_i18n_v2:';

  const state = {
    language: 'en',
    dir: 'ltr',
    bcp47: 'en-US',
    remote_controls_side: 'right',
    assistant_language: '',
    artifact_language: '',
    messages: {},
    namespaces: {},
    languages: [],
    loadedNamespaces: new Set(),
  };

  function hydrate(payload) {
    if (!payload || typeof payload !== 'object') return;
    if (payload.language) state.language = String(payload.language);
    if (payload.dir) state.dir = String(payload.dir);
    if (payload.bcp47) state.bcp47 = String(payload.bcp47);
    if (payload.remote_controls_side) state.remote_controls_side = String(payload.remote_controls_side);
    if (typeof payload.assistant_language === 'string') state.assistant_language = payload.assistant_language;
    if (typeof payload.artifact_language === 'string') state.artifact_language = payload.artifact_language;
    if (payload.messages && typeof payload.messages === 'object') {
      Object.assign(state.messages, payload.messages);
    }
    if (payload.namespaces && typeof payload.namespaces === 'object') {
      state.namespaces = { ...payload.namespaces };
    }
    if (Array.isArray(payload.languages)) state.languages = payload.languages;
  }

  function interpolate(text, vars) {
    if (!vars || typeof vars !== 'object') return text;
    return String(text).replace(/\{(\w+)\}/g, (match, name) => (
      Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : match
    ));
  }

  function t(key, fallback, vars) {
    let val;
    if (key && Object.prototype.hasOwnProperty.call(state.messages, key)) {
      val = state.messages[key];
      if (val && typeof val === 'object') {
        if (vars && typeof vars.count === 'number') {
          return tp(key, vars.count, vars, fallback);
        }
        val = val.other || Object.values(val)[0];
      }
    }
    const base = val !== undefined ? String(val) : (fallback !== undefined ? String(fallback) : String(key || ''));
    return vars ? interpolate(base, vars) : base;
  }

  function tp(key, count, vars, fallback) {
    const entry = key && Object.prototype.hasOwnProperty.call(state.messages, key)
      ? state.messages[key]
      : null;
    let template = fallback !== undefined ? String(fallback) : String(key || '');
    if (entry && typeof entry === 'object') {
      let category = 'other';
      try {
        category = new Intl.PluralRules(state.bcp47 || state.language || 'en').select(count);
      } catch (_) {
        category = count === 1 ? 'one' : 'other';
      }
      template = entry[category] || entry.other || Object.values(entry)[0] || template;
    } else if (typeof entry === 'string') {
      template = entry;
    }
    return interpolate(template, { count, ...(vars || {}) });
  }

  function formatNumber(value, options) {
    try {
      return new Intl.NumberFormat(state.bcp47 || state.language || 'en', options).format(value);
    } catch (_) {
      return String(value);
    }
  }

  function formatDate(value, options) {
    try {
      const dt = value instanceof Date ? value : new Date(value);
      return new Intl.DateTimeFormat(state.bcp47 || state.language || 'en', options).format(dt);
    } catch (_) {
      return String(value);
    }
  }

  function formatRelativeTime(value, unit, options) {
    try {
      return new Intl.RelativeTimeFormat(state.bcp47 || state.language || 'en', options).format(value, unit);
    } catch (_) {
      return `${value} ${unit}`;
    }
  }

  function bdi(text) {
    if (text === null || text === undefined) return '';
    return `\u2066${String(text)}\u2069`;
  }

  function applyDocumentDirection() {
    const html = document.documentElement;
    if (!html) return;
    html.lang = state.language || 'en';
    html.dir = state.dir === 'rtl' ? 'rtl' : 'ltr';
    html.classList.toggle('is-rtl', html.dir === 'rtl');
  }

  function apply(root) {
    const target = root || document.body;
    applyDocumentDirection();
    if (!target) return;

    target.querySelectorAll('[data-i18n]').forEach((el) => {
      const key = el.getAttribute('data-i18n');
      if (!key) return;
      if (!el.dataset.i18nOrig) el.dataset.i18nOrig = el.textContent;
      el.textContent = t(key, el.dataset.i18nOrig);
    });

    target.querySelectorAll('[data-i18n-title]').forEach((el) => {
      const key = el.getAttribute('data-i18n-title');
      if (!key) return;
      if (!el.dataset.i18nTitleOrig) el.dataset.i18nTitleOrig = el.getAttribute('title') || '';
      el.setAttribute('title', t(key, el.dataset.i18nTitleOrig));
    });

    target.querySelectorAll('[data-i18n-aria-label]').forEach((el) => {
      const key = el.getAttribute('data-i18n-aria-label');
      if (!key) return;
      if (!el.dataset.i18nAriaOrig) el.dataset.i18nAriaOrig = el.getAttribute('aria-label') || '';
      el.setAttribute('aria-label', t(key, el.dataset.i18nAriaOrig));
    });

    target.querySelectorAll('[data-i18n-placeholder]').forEach((el) => {
      const key = el.getAttribute('data-i18n-placeholder');
      if (!key) return;
      if (!el.dataset.i18nPlaceholderOrig) el.dataset.i18nPlaceholderOrig = el.getAttribute('placeholder') || '';
      el.setAttribute('placeholder', t(key, el.dataset.i18nPlaceholderOrig));
    });
  }

  function readCachedNamespace(lang, ns, hash) {
    if (!hash) return null;
    try {
      const raw = localStorage.getItem(`${CACHE_PREFIX}${lang}:${ns}:${hash}`);
      return raw ? JSON.parse(raw) : null;
    } catch (_) {
      return null;
    }
  }

  function writeCachedNamespace(lang, ns, hash, messages) {
    if (!hash) return;
    try {
      localStorage.setItem(`${CACHE_PREFIX}${lang}:${ns}:${hash}`, JSON.stringify(messages));
    } catch (_) {
      // Ignore storage quota errors.
    }
  }

  async function loadNamespace(lang, ns, hash) {
    const cacheId = `${lang}:${ns}:${hash || ''}`;
    if (state.loadedNamespaces.has(cacheId)) return;

    const cached = readCachedNamespace(lang, ns, hash);
    if (cached && typeof cached === 'object') {
      Object.assign(state.messages, cached);
      state.loadedNamespaces.add(cacheId);
      return;
    }

    const query = hash ? `?v=${encodeURIComponent(hash)}` : '';
    const resp = await fetch(`/api/i18n/${encodeURIComponent(lang)}/${encodeURIComponent(ns)}${query}`);
    if (!resp.ok) throw new Error(`Failed to load i18n namespace ${ns}`);
    const data = await resp.json();
    if (data && data.messages && typeof data.messages === 'object') {
      Object.assign(state.messages, data.messages);
      writeCachedNamespace(lang, ns, data.hash || hash, data.messages);
      state.loadedNamespaces.add(cacheId);
    }
  }

  async function loadBootNamespaces() {
    const entries = Object.entries(state.namespaces || {});
    if (!entries.length) return;
    await Promise.all(entries.map(([ns, hash]) => loadNamespace(state.language, ns, hash).catch(() => {})));
    apply(document.body);
  }

  async function refreshCatalog(lang) {
    const query = lang ? `?lang=${encodeURIComponent(lang)}` : '';
    const resp = await fetch(`/api/i18n${query}`);
    if (!resp.ok) throw new Error('Failed to load i18n catalog');
    const data = await resp.json();
    state.messages = {};
    state.loadedNamespaces.clear();
    hydrate(data);
    apply(document.body);
    return data;
  }

  async function setLanguage(lang) {
    const resp = await fetch('/api/preferences', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ui_language: lang }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || 'Failed to update language');
    }
    const saved = await resp.json();
    await refreshCatalog(saved.ui_language || lang);
    window.dispatchEvent(new CustomEvent('decisions:language-changed', { detail: { ...state } }));
    return saved;
  }

  async function setRemoteControlsSide(side) {
    const normalized = side === 'left' ? 'left' : 'right';
    const resp = await fetch('/api/preferences', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ remote_controls_side: normalized }),
    });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || 'Failed to update remote controls position');
    }
    const saved = await resp.json();
    state.remote_controls_side = saved.remote_controls_side || normalized;
    window.dispatchEvent(new CustomEvent('decisions:remote-side-changed', { detail: { remote_controls_side: state.remote_controls_side } }));
    return saved;
  }

  // Hydrate from lightweight bootstrap (or legacy full catalog if present).
  if (window.__DECISIONS_I18N_BOOT__) {
    hydrate(window.__DECISIONS_I18N_BOOT__);
  } else if (window.__DECISIONS_I18N__) {
    hydrate(window.__DECISIONS_I18N__);
  }

  // Live cross-tab & remote sync via SSE events_stream.js.
  window.addEventListener('decisionsai-event', (ev) => {
    const detail = ev && ev.detail ? ev.detail : null;
    if (!detail) return;
    const payload = detail.data || detail;
    if (detail.type !== 'settings_updated' && payload.type !== 'settings_updated') return;
    if (payload.remote_controls_side && payload.remote_controls_side !== state.remote_controls_side) {
      state.remote_controls_side = payload.remote_controls_side;
      window.dispatchEvent(new CustomEvent('decisions:remote-side-changed', { detail: { remote_controls_side: state.remote_controls_side } }));
    }
    if (payload.ui_language && payload.ui_language !== state.language) {
      refreshCatalog(payload.ui_language)
        .then(() => {
          window.dispatchEvent(new CustomEvent('decisions:language-changed', { detail: { ...state } }));
        })
        .catch(() => {});
    }
  });

  window.DecisionsI18n = {
    get language() { return state.language; },
    get dir() { return state.dir; },
    get bcp47() { return state.bcp47; },
    get remoteControlsSide() { return state.remote_controls_side; },
    get languages() { return state.languages; },
    t,
    tp,
    bdi,
    formatNumber,
    formatDate,
    formatRelativeTime,
    apply,
    loadNamespace,
    refreshCatalog,
    setLanguage,
    setRemoteControlsSide,
  };

  function onReady() {
    apply(document.body);
    if (window.__DECISIONS_I18N_BOOT__ && !Object.keys(state.messages).length) {
      loadBootNamespaces();
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', onReady);
  } else {
    onReady();
  }
})();
