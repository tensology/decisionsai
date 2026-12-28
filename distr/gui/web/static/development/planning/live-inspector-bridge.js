/* Read-only DOM inspector bridge injected into proxied local live-preview iframes. */
(function () {
    if (window.__decisionsInspectorBridge) return;
    window.__decisionsInspectorBridge = true;

    let inspectActive = false;
    let pinActive = false;
    let selectedEl = null;

    const hoverBox = document.createElement('div');
    hoverBox.setAttribute('data-decisions-inspector', 'hover');
    Object.assign(hoverBox.style, {
        position: 'fixed',
        pointerEvents: 'none',
        zIndex: '2147483646',
        border: '1px solid #3b82f6',
        background: 'rgba(59, 130, 246, 0.10)',
        boxSizing: 'border-box',
        display: 'none',
    });

    const hoverLabel = document.createElement('span');
    Object.assign(hoverLabel.style, {
        position: 'absolute',
        left: '0',
        top: '-20px',
        padding: '1px 6px',
        borderRadius: '3px',
        background: '#2563eb',
        color: '#ffffff',
        fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
        fontSize: '10px',
        lineHeight: '16px',
        whiteSpace: 'nowrap',
        pointerEvents: 'none',
    });
    hoverBox.appendChild(hoverLabel);

    const selectBox = document.createElement('div');
    selectBox.setAttribute('data-decisions-inspector', 'select');
    Object.assign(selectBox.style, {
        position: 'fixed',
        pointerEvents: 'none',
        zIndex: '2147483647',
        border: '1.5px solid #2563eb',
        background: 'rgba(37, 99, 235, 0.08)',
        boxSizing: 'border-box',
        display: 'none',
    });

    function ensureOverlays() {
        if (!document.body) return;
        if (!hoverBox.isConnected) document.body.appendChild(hoverBox);
        if (!selectBox.isConnected) document.body.appendChild(selectBox);
    }

    function cssEscape(val) {
        return String(val || '').replace(/[^a-zA-Z0-9_-]/g, (ch) => '\\' + ch);
    }

    function buildSelector(el) {
        if (!el || el.nodeType !== 1) return '';
        if (el.id) return '#' + cssEscape(el.id);
        const tid = el.getAttribute && el.getAttribute('data-testid');
        if (tid) return `[data-testid="${String(tid).replace(/"/g, '\\"')}"]`;
        const parts = [];
        let cur = el;
        let depth = 0;
        while (cur && cur.nodeType === 1 && depth < 4) {
            let part = cur.tagName.toLowerCase();
            if (cur.id) {
                parts.unshift('#' + cssEscape(cur.id));
                break;
            }
            const cls = typeof cur.className === 'string'
                ? cur.className.trim().split(/\s+/).filter((c) => c && c.length < 36 && !/[:\[\]\/]/.test(c)).slice(0, 2)
                : [];
            if (cls.length) part += '.' + cls.map(cssEscape).join('.');
            const parent = cur.parentElement;
            if (parent) {
                const same = Array.from(parent.children).filter((c) => c.tagName === cur.tagName);
                if (same.length > 1) part += `:nth-of-type(${same.indexOf(cur) + 1})`;
            }
            parts.unshift(part);
            cur = parent;
            depth += 1;
        }
        return parts.join(' > ');
    }

    function describeElement(el) {
        const rect = el.getBoundingClientRect();
        const st = window.getComputedStyle(el);
        const sx = window.scrollX || 0;
        const sy = window.scrollY || 0;
        const classes = typeof el.className === 'string'
            ? el.className.trim().split(/\s+/).filter(Boolean).slice(0, 8)
            : [];
        const text = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('alt') || '')
            .replace(/\s+/g, ' ')
            .trim()
            .slice(0, 160);
        return {
            id: el.id ? `dom-${el.id}` : `dom-${el.tagName.toLowerCase()}`,
            selector: buildSelector(el).slice(0, 220),
            tag: el.tagName.toLowerCase(),
            role: (el.getAttribute('role') || '').slice(0, 40),
            text,
            attrs: {
                id: (el.id || '').slice(0, 80),
                testid: (el.getAttribute('data-testid') || '').slice(0, 80),
                component: (el.getAttribute('data-component') || '').slice(0, 80),
                classes,
            },
            rect: {
                x: Math.max(0, Math.round(rect.left + sx)),
                y: Math.max(0, Math.round(rect.top + sy)),
                w: Math.round(rect.width),
                h: Math.round(rect.height),
            },
            styles: {
                display: (st.display || '').slice(0, 32),
                gap: (st.gap && st.gap !== 'normal' ? st.gap : '').slice(0, 32),
                padding: (st.padding || '').slice(0, 40),
                margin: (st.margin || '').slice(0, 40),
                fontSize: (st.fontSize || '').slice(0, 24),
                fontWeight: (st.fontWeight || '').slice(0, 24),
                color: (st.color || '').slice(0, 40),
                bg: (st.backgroundColor || '').slice(0, 40),
                radius: (st.borderRadius || '').slice(0, 32),
            },
        };
    }

    function positionBox(box, el, withLabel) {
        if (!el || !el.getBoundingClientRect) {
            box.style.display = 'none';
            return;
        }
        const r = el.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) {
            box.style.display = 'none';
            return;
        }
        ensureOverlays();
        box.style.display = 'block';
        box.style.left = `${Math.round(r.left)}px`;
        box.style.top = `${Math.round(r.top)}px`;
        box.style.width = `${Math.round(r.width)}px`;
        box.style.height = `${Math.round(r.height)}px`;
        if (withLabel) {
            const tag = el.tagName.toLowerCase();
            hoverLabel.textContent = `${tag} · ${Math.round(r.width)}x${Math.round(r.height)}`;
            hoverLabel.style.top = r.top < 22 ? '2px' : '-20px';
        }
    }

    function isOwnOverlay(target) {
        return Boolean(target && target.closest && target.closest('[data-decisions-inspector]'));
    }

    document.addEventListener('mousemove', (ev) => {
        if (!inspectActive && !pinActive) return;
        const target = ev.target;
        if (!target || target.nodeType !== 1 || isOwnOverlay(target)) return;
        positionBox(hoverBox, target, true);
    }, true);

    document.addEventListener('mouseleave', () => {
        hoverBox.style.display = 'none';
    }, true);

    document.addEventListener('click', (ev) => {
        if (!inspectActive && !pinActive) return;
        const target = ev.target;
        if (!target || target.nodeType !== 1 || isOwnOverlay(target)) return;
        ev.preventDefault();
        ev.stopPropagation();
        selectedEl = target;
        positionBox(selectBox, selectedEl, false);
        const docW = Math.max(document.documentElement.scrollWidth || 1, window.innerWidth || 1);
        const docH = Math.max(document.documentElement.scrollHeight || 1, window.innerHeight || 1);
        const xPct = Math.max(0, Math.min(100, (((ev.clientX + (window.scrollX || 0)) / docW) * 100)));
        const yPct = Math.max(0, Math.min(100, (((ev.clientY + (window.scrollY || 0)) / docH) * 100)));
        window.parent.postMessage({
            type: 'decisions-element-select',
            element: describeElement(target),
            x_pct: Math.round(xPct * 100) / 100,
            y_pct: Math.round(yPct * 100) / 100,
            pinMode: pinActive,
        }, '*');
    }, true);

    window.addEventListener('scroll', () => {
        if (selectedEl && (inspectActive || pinActive)) {
            positionBox(selectBox, selectedEl, false);
        }
    }, true);

    window.addEventListener('message', (ev) => {
        const msg = ev && ev.data;
        if (!msg || typeof msg !== 'object') return;
        if (msg.type === 'decisions-inspector-mode') {
            inspectActive = Boolean(msg.inspect);
            pinActive = Boolean(msg.pinMode);
            if (!inspectActive && !pinActive) {
                hoverBox.style.display = 'none';
                selectBox.style.display = 'none';
                document.documentElement.style.cursor = '';
            } else {
                document.documentElement.style.cursor = pinActive ? 'crosshair' : 'default';
            }
        } else if (msg.type === 'decisions-inspector-highlight' && msg.selector) {
            try {
                const found = document.querySelector(msg.selector);
                if (found) {
                    selectedEl = found;
                    positionBox(selectBox, found, false);
                }
            } catch {
                /* ignore invalid selectors */
            }
        }
    });

    window.parent.postMessage({ type: 'decisions-inspector-ready' }, '*');
})();
