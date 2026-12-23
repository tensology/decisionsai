/* DecisionsAI Web UI Internationalization & Preferences runtime.
 * Supports all languages in distr/core/locales/languages.json with:
 * - Instant #ui_language binding on every page/tab
 * - Explicit [data-i18n*] translation + automatic DOM text/attribute translation
 * - Debounced MutationObserver for dynamically JS-rendered UI (Agents, Actions,
 *   Snippets, Development, Calendar, modals, toasts)
 * - Content-hashed immutable namespace caching + live SSE cross-tab sync
 * - Native Intl.PluralRules, Intl.NumberFormat, Intl.DateTimeFormat, Intl.RelativeTimeFormat
 */
(function () {
  const CACHE_PREFIX = 'decisions_i18n_v3:';
  const SKIP_TAGS = new Set(['SCRIPT', 'STYLE', 'CODE', 'PRE', 'TEXTAREA', 'NOSCRIPT', 'SVG']);
  const SKIP_SELECTOR = '[data-i18n], [data-no-i18n], #ui_language, .message-content, .markdown-body, .terminal-output, .xterm';

  const textTranslations = new WeakMap();
  const attributeTranslations = new WeakMap();
  const observedAttributes = ['placeholder', 'title', 'aria-label'];
  const observerOptions = {
    childList: true, subtree: true, characterData: true,
    attributes: true, attributeFilter: observedAttributes,
  };
  let isApplying = false;
  let observer = null;
  let pendingRoots = new Set();
  let rafScheduled = false;
  let lastLocalSwitchAt = 0;
  let catalogRequest = 0;
  let languageSave = Promise.resolve();

  const state = {
    language: 'en',
    dir: 'ltr',
    bcp47: 'en-US',
    remote_controls_side: 'right',
    assistant_language: '',
    artifact_language: '',
    messages: {},
    phrases: {},
    phrasesLower: {},
    namespaces: {},
    languages: [],
    loadedNamespaces: new Set(),
  };

  function normalizeSpace(str) {
    return String(str || '').replace(/\s+/g, ' ').trim();
  }

  function rebuildPhraseIndex() {
    const exact = {};
    const lower = {};
    const src = state.phrases || {};
    for (const [en, loc] of Object.entries(src)) {
      if (typeof en !== 'string' || typeof loc !== 'string' || !en || !loc) continue;
      const key = normalizeSpace(en);
      exact[key] = loc;
      lower[key.toLowerCase()] = loc;
    }
    state.phrases = exact;
    state.phrasesLower = lower;
  }

  function lookupPhrase(text) {
    const norm = normalizeSpace(text);
    if (!norm) return null;
    if (Object.prototype.hasOwnProperty.call(state.phrases, norm)) {
      return state.phrases[norm];
    }
    const low = norm.toLowerCase();
    if (Object.prototype.hasOwnProperty.call(state.phrasesLower, low)) {
      return state.phrasesLower[low];
    }
    // Dynamic parameterized UI patterns (Calendar, Automations, Chat, Settings)
    let m;
    if ((m = /^(\d+)\s+recurring$/i.exec(norm))) {
      return interpolate(t('ui.pat.recurring', '{count} recurring'), { count: Number(m[1]) });
    }
    if ((m = /^(\d+)\s+automations?$/i.exec(norm))) {
      return interpolate(t('ui.pat.automations', '{count} automations'), { count: Number(m[1]) });
    }
    if ((m = /^(\d+)\s+selected$/i.exec(norm))) {
      return interpolate(t('ui.pat.selected', '{count} selected'), { count: Number(m[1]) });
    }
    if ((m = /^Load earlier messages \((\d+) older\)$/i.exec(norm))) {
      return interpolate(t('ui.pat.load_earlier', 'Load earlier messages ({count} older)'), { count: Number(m[1]) });
    }
    if ((m = /^System default:\s*(.+)$/i.exec(norm))) {
      return interpolate(t('ui.pat.system_default', 'System default: {value}'), { value: m[1] });
    }
    return null;
  }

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
    if (payload.phrases && typeof payload.phrases === 'object') {
      Object.assign(state.phrases, payload.phrases);
      rebuildPhraseIndex();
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

  function translateTextNodes(root) {
    if (!root || (root.nodeType !== 1 && root.nodeType !== 9)) return;
    const isEnglish = state.language === 'en';
    const hasPhrases = Object.keys(state.phrases).length > 0;
    if (!isEnglish && !hasPhrases) return;

    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      const parent = node.parentElement;
      if (!parent || SKIP_TAGS.has(parent.tagName)) continue;
      if (parent.closest && parent.closest(SKIP_SELECTOR)) continue;
      const raw = node.nodeValue || '';
      const trimmed = raw.trim();
      if (!trimmed) continue;

      let entry = textTranslations.get(node);
      if (!entry || raw !== entry.rendered) {
        if (trimmed.length > 420) continue;
        entry = { source: raw, rendered: raw };
        textTranslations.set(node, entry);
      }
      const origRaw = entry.source;
      const translated = isEnglish ? null : lookupPhrase(origRaw);
      let nextVal = origRaw;
      if (translated) {
        const origTrimmed = origRaw.trim();
        const leadIdx = origRaw.indexOf(origTrimmed);
        const lead = leadIdx > 0 ? origRaw.slice(0, leadIdx) : '';
        const trail = leadIdx >= 0 ? origRaw.slice(leadIdx + origTrimmed.length) : '';
        nextVal = lead + translated + trail;
      }
      entry.rendered = nextVal;
      if (raw !== nextVal) node.nodeValue = nextVal;
    }
  }

  function translateAttributes(root) {
    if (!root || (root.nodeType !== 1 && root.nodeType !== 9)) return;
    const isEnglish = state.language === 'en';
    const hasPhrases = Object.keys(state.phrases).length > 0;
    if (!isEnglish && !hasPhrases) return;

    for (const attr of observedAttributes) {
      root.querySelectorAll(`[${attr}]`).forEach((el) => {
        if (el.hasAttribute(`data-i18n-${attr}`)) return;
        if (el.closest && el.closest('[data-no-i18n]')) return;
        const current = el.getAttribute(attr) || '';
        if (!current.trim()) return;
        let entries = attributeTranslations.get(el);
        if (!entries) {
          entries = {};
          attributeTranslations.set(el, entries);
        }
        let entry = entries[attr];
        if (!entry || current !== entry.rendered) {
          entry = entries[attr] = { source: current, rendered: current };
        }
        const next = (isEnglish ? null : lookupPhrase(entry.source)) ?? entry.source;
        entry.rendered = next;
        if (current !== next) el.setAttribute(attr, next);
      });
    }
  }

  function apply(root) {
    const target = root || document.body;
    applyDocumentDirection();
    if (!target) return;

    isApplying = true;
    try {
      const hasMessages = Object.keys(state.messages).length > 0;
      if (hasMessages) {
        target.querySelectorAll('[data-i18n]').forEach((el) => {
          const key = el.getAttribute('data-i18n');
          if (!key) return;
          if (!el.dataset.i18nOrig) el.dataset.i18nOrig = el.textContent;
          const next = t(key, el.dataset.i18nOrig);
          if (el.textContent !== next) el.textContent = next;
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

      translateTextNodes(target);
      translateAttributes(target);
    } finally {
      isApplying = false;
    }
  }

  function startObserver() {
    if (observer || !document.body || typeof MutationObserver === 'undefined') return;
    observer = new MutationObserver((mutations) => {
      if (isApplying || state.language === 'en') return;
      for (const m of mutations) {
        if (m.type === 'childList') {
          for (const node of m.addedNodes) {
            if (node.nodeType === 1 || node.nodeType === 3) pendingRoots.add(m.target);
          }
        } else if (m.target.parentElement) {
          pendingRoots.add(m.target.parentElement);
        }
      }
      if (pendingRoots.size && !rafScheduled) {
        rafScheduled = true;
        requestAnimationFrame(() => {
          rafScheduled = false;
          const roots = Array.from(pendingRoots);
          pendingRoots.clear();
          observer.disconnect();
          try {
            for (const r of roots) {
              if (document.body.contains(r)) apply(r);
            }
          } finally {
            observer.observe(document.body, observerOptions);
          }
        });
      }
    });
    observer.observe(document.body, observerOptions);
  }

  function readCachedCatalog(lang, version) {
    if (!version) return null;
    try {
      const raw = localStorage.getItem(`${CACHE_PREFIX}${lang}:${version}`);
      return raw ? JSON.parse(raw) : null;
    } catch (_) {
      return null;
    }
  }

  function writeCachedCatalog(lang, version, data) {
    if (!version) return;
    try {
      localStorage.setItem(`${CACHE_PREFIX}${lang}:${version}`, JSON.stringify(data));
    } catch (_) {
      // Ignore storage quota errors.
    }
  }

  async function refreshCatalog(lang, versionHint) {
    const request = ++catalogRequest;
    const targetLang = lang || state.language || 'en';
    const cached = readCachedCatalog(targetLang, versionHint);
    if (cached && cached.messages) {
      state.messages = {};
      state.phrases = {};
      state.phrasesLower = {};
      hydrate(cached);
      apply(document.body);
      syncLanguageSelector();
      return cached;
    }

    const query = lang ? `?lang=${encodeURIComponent(lang)}` : '';
    const resp = await fetch(`/api/i18n${query}`, { cache: 'no-cache' });
    if (!resp.ok) throw new Error('Failed to load i18n catalog');
    const data = await resp.json();
    if (request !== catalogRequest) return data;
    state.messages = {};
    state.phrases = {};
    state.phrasesLower = {};
    hydrate(data);
    if (versionHint) writeCachedCatalog(state.language, versionHint, data);
    apply(document.body);
    syncLanguageSelector();
    return data;
  }

  function syncLanguageSelector() {
    const sel = document.getElementById('ui_language');
    if (sel && state.language && sel.value !== state.language) {
      if ([...sel.options].some((opt) => opt.value === state.language)) {
        sel.value = state.language;
      }
    }
  }

  function bindLanguageSelector() {
    const sel = document.getElementById('ui_language');
    if (!sel || sel.dataset.i18nBound === '1') return;
    sel.dataset.i18nBound = '1';
    syncLanguageSelector();
    sel.addEventListener('change', async () => {
      const nextLang = sel.value || 'en';
      try {
        await setLanguage(nextLang);
        if (typeof window.showToast === 'function') {
          window.showToast(t('settings.language.saved', 'Language updated'), 'success');
        }
      } catch (err) {
        console.error('Failed to switch language:', err);
        if (typeof window.showToast === 'function') {
          window.showToast((err && err.message) || 'Failed to switch language', 'error');
        }
      }
    });
  }

  async function setLanguage(lang) {
    lastLocalSwitchAt = Date.now();
    // Apply the new language catalog immediately for zero-latency UI switching,
    // while persisting + broadcasting in parallel.
    const catalogPromise = refreshCatalog(lang);
    const savePromise = languageSave.catch(() => {}).then(() => fetch('/api/preferences', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ui_language: lang }),
    })).then(async (resp) => {
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || 'Failed to update language');
      }
      return resp.json();
    });
    languageSave = savePromise;
    const [, saved] = await Promise.all([catalogPromise, savePromise]);
    if (languageSave === savePromise) {
      lastLocalSwitchAt = Date.now();
      window.dispatchEvent(new CustomEvent('decisions:language-changed', { detail: { ...state } }));
    }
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
      if (Date.now() - lastLocalSwitchAt < 2500) return;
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
    refreshCatalog,
    setLanguage,
    setRemoteControlsSide,
  };

  function onReady() {
    bindLanguageSelector();
    startObserver();
    apply(document.body);
    const boot = window.__DECISIONS_I18N_BOOT__;
    if (boot && (!Object.keys(state.messages).length || (state.language !== 'en' && !Object.keys(state.phrases).length))) {
      refreshCatalog(state.language, boot.version).catch(() => {});
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', onReady);
  } else {
    onReady();
  }
})();
