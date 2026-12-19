/* DecisionsAI Web UI Internationalization & Preferences runtime.
 * Supports en, es, fr, ar (with automatic RTL flipping for ar).
 */
(function () {
  const originalTextMap = new WeakMap();
  const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'CODE', 'PRE', 'TEXTAREA', 'NOSCRIPT', 'SVG']);

  const state = {
    language: 'en',
    dir: 'ltr',
    remote_controls_side: 'right',
    messages: {},
    phrases: {},
    languages: [],
  };

  function hydrate(payload) {
    if (!payload || typeof payload !== 'object') return;
    if (payload.language) state.language = String(payload.language);
    if (payload.dir) state.dir = String(payload.dir);
    if (payload.remote_controls_side) state.remote_controls_side = String(payload.remote_controls_side);
    if (payload.messages && typeof payload.messages === 'object') state.messages = payload.messages;
    if (payload.phrases && typeof payload.phrases === 'object') state.phrases = payload.phrases;
    if (Array.isArray(payload.languages)) state.languages = payload.languages;
  }

  function t(key, fallback) {
    if (key && Object.prototype.hasOwnProperty.call(state.messages, key)) {
      return state.messages[key];
    }
    return fallback !== undefined ? fallback : key;
  }

  function applyDocumentDirection() {
    const html = document.documentElement;
    if (!html) return;
    html.lang = state.language || 'en';
    html.dir = state.dir === 'rtl' ? 'rtl' : 'ltr';
    html.classList.toggle('is-rtl', html.dir === 'rtl');
  }

  function translateTextNodes(root) {
    if (!root) return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const phrases = state.phrases || {};
    const isEnglish = state.language === 'en';
    let node;
    while ((node = walker.nextNode())) {
      const parent = node.parentElement;
      if (!parent || SKIP_TAGS.has(parent.tagName)) continue;
      if (parent.closest && parent.closest('[data-i18n], [data-no-i18n]')) continue;
      const raw = node.nodeValue || '';
      const trimmed = raw.trim();
      if (!trimmed) continue;

      if (!originalTextMap.has(node)) {
        originalTextMap.set(node, raw);
      }
      const origRaw = originalTextMap.get(node);
      const origTrimmed = origRaw.trim();

      if (isEnglish) {
        if (node.nodeValue !== origRaw) node.nodeValue = origRaw;
        continue;
      }
      const translated = phrases[origTrimmed];
      if (translated && translated !== trimmed) {
        const lead = origRaw.slice(0, origRaw.indexOf(origTrimmed));
        const trail = origRaw.slice(origRaw.indexOf(origTrimmed) + origTrimmed.length);
        node.nodeValue = lead + translated + trail;
      }
    }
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

    translateTextNodes(target);
  }

  async function refreshCatalog(lang) {
    const query = lang ? `?lang=${encodeURIComponent(lang)}` : '';
    const resp = await fetch(`/api/i18n${query}`, { cache: 'no-store' });
    if (!resp.ok) throw new Error('Failed to load i18n catalog');
    const data = await resp.json();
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

  if (window.__DECISIONS_I18N__) {
    hydrate(window.__DECISIONS_I18N__);
  }

  window.DecisionsI18n = {
    get language() { return state.language; },
    get dir() { return state.dir; },
    get remoteControlsSide() { return state.remote_controls_side; },
    get languages() { return state.languages; },
    t,
    apply,
    refreshCatalog,
    setLanguage,
    setRemoteControlsSide,
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => apply(document.body));
  } else {
    apply(document.body);
  }
})();
