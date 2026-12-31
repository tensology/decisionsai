import { createSceneEditorApi, mountOpenPencilEditor } from './open-pencil-editor.js?v=20270114-openpencil1';

const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
}[c]));

const PIN_INTENTS = [
    { value: 'layout', label: 'Fix layout' },
    { value: 'copy', label: 'Edit copy' },
    { value: 'reorder', label: 'Move' },
    { value: 'remove', label: 'Remove' },
    { value: 'restyle', label: 'Restyle' },
    { value: 'note', label: 'Note' },
];

function intentLabel(intent) {
    return PIN_INTENTS.find((i) => i.value === intent)?.label || 'Note';
}

function isConcreteRoute(route) {
    const r = String(route || '').trim();
    return Boolean(r && r.startsWith('/') && !/[:<>*]/.test(r) && !r.includes('..'));
}

function formatTokens(el) {
    if (!el) return [];
    const tokens = [];
    const r = el.rect || {};
    if (r.w && r.h) tokens.push(`${Math.round(r.w)}x${Math.round(r.h)}`);
    const st = el.styles || {};
    if (st.display) tokens.push(st.display);
    if (st.gap && st.gap !== '0px') tokens.push(`gap ${st.gap}`);
    if (st.padding && st.padding !== '0px') tokens.push(`pad ${st.padding}`);
    if (st.fontSize) tokens.push(`${st.fontSize}${st.fontWeight && st.fontWeight !== '400' ? `/${st.fontWeight}` : ''}`);
    if (st.color) tokens.push(st.color);
    return tokens;
}

/**
 * Mount the full-bleed Live Page Studio into `surface`.
 * Supports Live proxied iframe (when local dev server is up) and high-DPI Snapshot
 * with interactive DOM bounding-box overlay, bottom inspector strip, and visual pins.
 */
export function mountLivePageStudio(surface, {
    workspaceId,
    screenId,
    route = '',
    lane = 'public',
    pageLabel = '',
    shotUrl = '',
    phoneShotUrl = '',
    beforeUrl = '',
    beforeAvailable = false,
    agentTurnCompleted = false,
    liveAvailable = false,
    state,
    api,
    toast,
    onRecapture,
    onSendToAgent,
    onDiffCleared,
}) {
    const studioState = state || {};
    if (!studioState.viewport) studioState.viewport = 'wide';
    if (typeof studioState.inspect !== 'boolean') studioState.inspect = true;
    if (typeof studioState.pinMode !== 'boolean') studioState.pinMode = false;
    const canLive = Boolean(liveAvailable && isConcreteRoute(route));
    if (!studioState.sourceMode || (studioState.sourceMode === 'live' && !canLive)) {
        studioState.sourceMode = canLive ? 'live' : 'snapshot';
    }

    let elementMap = { viewport: { width: 1440, height: 900 }, elements: [], source_file: '' };
    let pins = [];
    let selectedElement = null;
    let hoveredElement = null;
    let activePopoverPinId = null;
    let resizeObserver = null;
    let afterShotUrl = shotUrl || '';
    let afterPhoneShotUrl = phoneShotUrl || '';
    let beforeUrlState = beforeAvailable
        ? (beforeUrl || (workspaceId && screenId ? `/api/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(screenId)}/before` : ''))
        : '';
    let diffMode = false;
    let splitPct = 50;
    let showPostTurnNudge = Boolean(agentTurnCompleted);
    let cacheStamp = Date.now();
    let sceneStatus = null;
    let selectedSceneRev = null;
    let tokensDrawerOpen = false;
    let penNoticeTimer = null;
    const withCache = (url) => {
        if (!url) return '';
        return `${url}${url.includes('?') ? '&' : '?'}t=${cacheStamp}`;
    };

    const previewRoute = encodeURIComponent(route || '/');
    const previewLane = encodeURIComponent(lane || '');
    const liveProxyUrl = `/api/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/live-preview?route=${previewRoute}&lane=${previewLane}`;
    const canDiffCapture = Boolean(workspaceId && screenId && isConcreteRoute(route) && api);
    const canOpenPencil = Boolean(workspaceId && screenId && api);

    surface.innerHTML = `<section class="plan-live-studio" style="position:relative" aria-label="Live Page Studio">
        <div class="plan-live-subbar">
            <div class="plan-live-source-group">
                <span class="plan-live-dot${canLive ? ' is-online' : ''}" aria-hidden="true"></span>
                <span class="plan-live-route" title="${esc(route || 'Unrouted')}">${esc(route || pageLabel || 'Page')}</span>
                ${canLive ? `<div class="plan-live-source-toggle plan-segmented" role="group" aria-label="Preview source">
                    <button type="button" data-live-source="live" aria-pressed="${studioState.sourceMode === 'live'}">Live</button>
                    <button type="button" data-live-source="snapshot" aria-pressed="${studioState.sourceMode === 'snapshot'}">Snapshot</button>
                </div>` : '<span class="plan-live-offline-tag">Snapshot overlay</span>'}
            </div>
            <div class="plan-live-subbar-right">
                <span class="plan-live-meta" data-live-meta></span>
                <span class="plan-live-pen-notice" data-pen-notice hidden role="status" aria-live="polite"></span>
                ${canOpenPencil ? `<div class="plan-live-pen-group" role="group" aria-label="OpenPencil scene sync">
                    <span class="plan-live-pen-label">OpenPencil</span>
                    <button type="button" class="plan-live-pen-btn" data-pen-export title="Compile DOM to planning/scenes/${esc(screenId)}.pen">Export .pen</button>
                    <button type="button" class="plan-live-pen-btn" data-pen-diff title="Diff edited .pen against baseline and attach to Plan Agent">Sync .pen diff</button>
                    <button type="button" class="plan-live-pen-btn" data-pen-tokens-toggle aria-pressed="false" title="Toggle Design Tokens and Compiled Scene Tree">Tokens</button>
                    <button type="button" class="plan-live-pen-btn" data-pen-edit title="Open the visual page editor for this scene">Edit page</button>
                </div>` : ''}
                ${canDiffCapture ? `<button type="button" class="plan-live-diff-btn" data-live-diff-toggle aria-pressed="false" ${beforeUrlState ? '' : 'hidden'} title="Toggle Before / After wipe comparison">Diff</button>` : ''}
                ${canDiffCapture ? `<button type="button" class="plan-live-diff-btn${showPostTurnNudge ? ' is-nudge' : ''}" data-live-diff-recapture title="Archive current shot as Before, recapture, and open Before / After diff">${showPostTurnNudge ? 'Agent done · Recapture &amp; Diff' : 'Recapture &amp; Diff'}</button>` : ''}
                ${onRecapture && isConcreteRoute(route) ? '<button type="button" class="plan-refresh-capture plan-refresh-capture-compact" data-live-recapture title="Recapture screenshot and DOM map">Refresh</button>' : ''}
            </div>
        </div>
        <div class="plan-live-stage-wrap">
            <div class="plan-live-stage" data-viewport="${esc(studioState.viewport)}" data-source="${esc(studioState.sourceMode)}"></div>
            <aside class="plan-live-tokens-drawer" data-pen-tokens-drawer aria-label="Design tokens and scene tree" hidden></aside>
        </div>
        <div class="plan-pen-editor-host" data-pen-editor-host hidden></div>
        <div class="plan-live-inspector" aria-label="Element inspector">
            <div class="plan-live-inspector-main" data-inspector-main>
                <span class="plan-live-inspector-hint">Hover or click any element to inspect box tokens and source location.</span>
            </div>
            <div class="plan-live-inspector-actions">
                <button type="button" class="header-button plan-live-action-btn" data-inspector-pin disabled>Pin note</button>
                <button type="button" class="header-button primary plan-live-action-btn" data-inspector-send>Send to Agent</button>
            </div>
        </div>
    </section>`;

    const rootEl = surface.querySelector('.plan-live-studio');
    const stageEl = rootEl.querySelector('.plan-live-stage');
    const metaEl = rootEl.querySelector('[data-live-meta]');
    const penNoticeEl = rootEl.querySelector('[data-pen-notice]');
    const penExportBtn = rootEl.querySelector('[data-pen-export]');
    const penEditBtn = rootEl.querySelector('[data-pen-edit]');
    const penEditorHost = rootEl.querySelector('[data-pen-editor-host]');
    const penDiffBtn = rootEl.querySelector('[data-pen-diff]');
    const penTokensToggleBtn = rootEl.querySelector('[data-pen-tokens-toggle]');
    const tokensDrawerEl = rootEl.querySelector('[data-pen-tokens-drawer]');
    const inspectorMain = rootEl.querySelector('[data-inspector-main]');
    const pinActionBtn = rootEl.querySelector('[data-inspector-pin]');
    const sendActionBtn = rootEl.querySelector('[data-inspector-send]');
    const diffToggleBtn = rootEl.querySelector('[data-live-diff-toggle]');
    const diffRecaptureBtn = rootEl.querySelector('[data-live-diff-recapture]');

    const emitSelectionContext = (extra = {}) => {
        const detail = {
            screen: {
                id: screenId,
                label: pageLabel,
                route,
                viewport: studioState.viewport || 'wide',
                source_file: elementMap.source_file || '',
                ...(selectedSceneRev ? {
                    scene_revision: selectedSceneRev.revision,
                    scene_digest: selectedSceneRev.digest,
                    scene_path: selectedSceneRev.scene_path,
                } : {}),
            },
            elements: selectedElement ? [selectedElement] : [],
            pins: pins.slice(),
            ...(extra.scene_diff ? { scene_diff: extra.scene_diff } : {}),
            ...(extra.agent_prompt ? { agent_prompt: extra.agent_prompt } : {}),
        };
        rootEl.dispatchEvent(new CustomEvent('decisions:studio-selection', { bubbles: true, detail }));
        return detail;
    };

    const showPenNotice = (text, { sticky = false } = {}) => {
        if (!penNoticeEl) return;
        if (penNoticeTimer) {
            clearTimeout(penNoticeTimer);
            penNoticeTimer = null;
        }
        if (!text) {
            penNoticeEl.textContent = '';
            penNoticeEl.hidden = true;
            return;
        }
        penNoticeEl.textContent = text;
        penNoticeEl.title = text;
        penNoticeEl.hidden = false;
        if (!sticky) {
            penNoticeTimer = setTimeout(() => {
                if (penNoticeEl.isConnected) {
                    penNoticeEl.hidden = true;
                    penNoticeEl.textContent = '';
                }
            }, 6000);
        }
    };

    const syncDiffButtons = () => {
        if (diffToggleBtn) {
            diffToggleBtn.hidden = !beforeUrlState;
            diffToggleBtn.setAttribute('aria-pressed', String(Boolean(diffMode && beforeUrlState)));
        }
        if (diffRecaptureBtn) {
            diffRecaptureBtn.classList.toggle('is-nudge', Boolean(showPostTurnNudge));
            if (!diffRecaptureBtn.disabled) {
                diffRecaptureBtn.textContent = showPostTurnNudge ? 'Agent done · Recapture & Diff' : 'Recapture & Diff';
            }
        }
    };

    const postToIframes = (payload) => {
        stageEl.querySelectorAll('iframe.plan-live-iframe').forEach((frame) => {
            try {
                frame.contentWindow?.postMessage(payload, '*');
            } catch {
                /* ignore cross-origin or unloaded frames */
            }
        });
    };

    const syncBridgeMode = () => {
        postToIframes({
            type: 'decisions-inspector-mode',
            inspect: Boolean(studioState.inspect),
            pinMode: Boolean(studioState.pinMode),
        });
        stageEl.classList.toggle('is-inspecting', Boolean(studioState.inspect));
        stageEl.classList.toggle('is-pinning', Boolean(studioState.pinMode));
    };

    const updateMeta = () => {
        const elCount = elementMap.elements?.length || 0;
        const pinCount = pins.length;
        const parts = [];
        if (elCount) parts.push(`${elCount} elements`);
        if (pinCount) parts.push(`${pinCount} pin${pinCount === 1 ? '' : 's'}`);
        metaEl.textContent = parts.join(' · ');
    };

    const findSourceHintForElement = (el) => {
        if (!el) return null;
        if (el.source_hint && el.source_hint.file) return el.source_hint;
        // Match against loaded elements.json (which carries server-resolved source_hint).
        const match = (elementMap.elements || []).find((cand) => {
            if (cand.selector && el.selector && cand.selector === el.selector) return true;
            if (cand.text && el.text && cand.tag === el.tag && cand.text === el.text) return true;
            return false;
        });
        return match?.source_hint?.file ? match.source_hint : null;
    };

    const renderInspector = () => {
        const target = selectedElement || hoveredElement;
        pinActionBtn.disabled = !selectedElement && !shotUrl && studioState.sourceMode !== 'live';
        if (!target) {
            inspectorMain.innerHTML = `<span class="plan-live-inspector-hint">${
                studioState.pinMode
                    ? 'Click anywhere on the page to drop a numbered visual pin.'
                    : 'Hover or click any element to inspect box tokens and source location.'
            }</span>`;
            return;
        }
        const tokens = formatTokens(target);
        const hint = findSourceHintForElement(target);
        const excerpt = target.text ? `"${target.text.slice(0, 64)}${target.text.length > 64 ? '...' : ''}"` : '';
        inspectorMain.innerHTML = `
            <span class="plan-live-insp-tag">${esc(target.tag || 'el')}</span>
            <code class="plan-live-insp-sel" title="${esc(target.selector || '')}">${esc(target.selector || target.tag || '')}</code>
            ${excerpt ? `<span class="plan-live-insp-text" title="${esc(target.text)}">${esc(excerpt)}</span>` : ''}
            <span class="plan-live-insp-tokens">${tokens.map((t) => `<span class="plan-live-token">${esc(t)}</span>`).join('')}</span>
            ${hint?.file ? `<button type="button" class="plan-live-source-badge" data-source-file="${esc(hint.file)}" data-source-line="${esc(hint.line)}" title="Click to copy source location (${esc(hint.match_kind || 'match')})">${esc(hint.file)}:${esc(hint.line)}</button>` : ''}
        `;
        const srcBtn = inspectorMain.querySelector('.plan-live-source-badge');
        if (srcBtn) {
            srcBtn.onclick = () => {
                const ref = `${srcBtn.dataset.sourceFile}:${srcBtn.dataset.sourceLine}`;
                rootEl.dispatchEvent(new CustomEvent('decisions:open-source', {
                    bubbles: true,
                    detail: { file: srcBtn.dataset.sourceFile, line: Number(srcBtn.dataset.sourceLine || 1) },
                }));
                if (navigator.clipboard?.writeText) {
                    navigator.clipboard.writeText(ref).catch(() => {});
                }
                toast?.(`Copied source location ${ref}`, 'info');
            };
        }
    };

    const persistPins = async (nextPins) => {
        pins = nextPins;
        updateMeta();
        renderPinsOverlay();
        emitSelectionContext();
        if (!workspaceId || !screenId || !api) return;
        try {
            const res = await api(`/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(screenId)}/pins`, {
                method: 'PUT',
                body: { pins },
            });
            if (Array.isArray(res?.pins)) {
                pins = res.pins;
                updateMeta();
                renderPinsOverlay();
                emitSelectionContext();
            }
        } catch (err) {
            toast?.(err?.message || 'Could not save visual pin.', 'error');
        }
    };

    const closePinPopover = () => {
        activePopoverPinId = null;
        stageEl.querySelector('.plan-live-pin-popover')?.remove();
    };

    const openPinPopover = (pin, anchorContainer) => {
        closePinPopover();
        activePopoverPinId = pin.id;
        const pop = document.createElement('div');
        pop.className = 'plan-live-pin-popover';
        pop.setAttribute('role', 'dialog');
        pop.setAttribute('aria-label', 'Pin note');
        const leftPct = Math.min(72, Math.max(4, Number(pin.x_pct || 50)));
        const topPct = Math.min(78, Math.max(4, Number(pin.y_pct || 20)));
        pop.style.left = `${leftPct}%`;
        pop.style.top = `${topPct}%`;
        pop.innerHTML = `
            <div class="plan-live-pin-pop-head">
                <strong>Pin #${pins.findIndex((p) => p.id === pin.id) + 1}</strong>
                ${pin.selector ? `<code title="${esc(pin.selector)}">${esc(pin.selector.slice(0, 36))}</code>` : ''}
                <button type="button" class="plan-live-pin-close" data-pin-close aria-label="Close pin editor">×</button>
            </div>
            <div class="plan-live-pin-intents" role="group" aria-label="Change intent">
                ${PIN_INTENTS.map((item) => `<button type="button" data-pin-intent="${item.value}" aria-pressed="${pin.intent === item.value}">${esc(item.label)}</button>`).join('')}
            </div>
            <textarea class="plan-live-pin-note" rows="3" maxlength="1000" placeholder="Describe what should change here...">${esc(pin.note || '')}</textarea>
            <div class="plan-live-pin-pop-foot">
                <button type="button" class="plan-live-pin-del" data-pin-delete>Delete</button>
                <button type="button" class="header-button primary" data-pin-save>Save pin</button>
            </div>
        `;
        let chosenIntent = pin.intent || 'note';
        pop.querySelectorAll('[data-pin-intent]').forEach((btn) => {
            btn.onclick = () => {
                chosenIntent = btn.dataset.pinIntent;
                pop.querySelectorAll('[data-pin-intent]').forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
            };
        });
        pop.querySelector('[data-pin-close]').onclick = () => closePinPopover();
        pop.querySelector('[data-pin-delete]').onclick = async () => {
            closePinPopover();
            await persistPins(pins.filter((p) => p.id !== pin.id));
        };
        pop.querySelector('[data-pin-save]').onclick = async () => {
            const noteVal = pop.querySelector('.plan-live-pin-note').value.trim();
            const updated = pins.map((p) => (p.id === pin.id ? { ...p, intent: chosenIntent, note: noteVal } : p));
            closePinPopover();
            await persistPins(updated);
        };
        pop.addEventListener('keydown', (ev) => {
            if (ev.key === 'Escape') closePinPopover();
        });
        (anchorContainer || stageEl).appendChild(pop);
        pop.querySelector('.plan-live-pin-note')?.focus();
    };

    const addPinAt = async ({ x_pct, y_pct, element, container }) => {
        const hint = findSourceHintForElement(element);
        const newPin = {
            id: `pin-${Date.now().toString(36)}`,
            selector: element?.selector || '',
            x_pct: Math.max(0, Math.min(100, Math.round(Number(x_pct || 50) * 100) / 100)),
            y_pct: Math.max(0, Math.min(100, Math.round(Number(y_pct || 50) * 100) / 100)),
            rect: element?.rect || {},
            intent: 'note',
            note: '',
            source_hint: hint || {},
            created_at: new Date().toISOString(),
        };
        pins = [...pins, newPin];
        updateMeta();
        renderPinsOverlay();
        openPinPopover(newPin, container);
    };

    const renderPinsOverlay = () => {
        stageEl.querySelectorAll('.plan-live-pins-layer').forEach((layer) => {
            layer.innerHTML = pins.map((pin, idx) => `
                <button type="button" class="plan-live-pin-badge is-${esc(pin.intent || 'note')}"
                    data-pin-id="${esc(pin.id)}"
                    style="left:${Number(pin.x_pct || 0)}%;top:${Number(pin.y_pct || 0)}%;"
                    title="#${idx + 1} ${esc(intentLabel(pin.intent))}${pin.note ? ': ' + esc(pin.note) : ''}">
                    <span>${idx + 1}</span>
                </button>
            `).join('');
            layer.querySelectorAll('[data-pin-id]').forEach((btn) => {
                btn.onclick = (ev) => {
                    ev.stopPropagation();
                    const found = pins.find((p) => p.id === btn.dataset.pinId);
                    if (found) openPinPopover(found, layer.parentElement);
                };
            });
        });
    };

    const renderSnapshotOverlay = (overlayEl) => {
        if (!overlayEl) return;
        const vpW = Math.max(1, Number(elementMap.viewport?.width || 1440));
        const vpH = Math.max(1, Number(elementMap.viewport?.height || 900));
        const els = elementMap.elements || [];
        overlayEl.innerHTML = '';
        for (const el of els) {
            const r = el.rect || {};
            if (!r.w || !r.h) continue;
            const box = document.createElement('button');
            box.type = 'button';
            box.className = 'plan-live-el-box';
            if (selectedElement && selectedElement.id === el.id) box.classList.add('is-selected');
            box.style.left = `${(r.x / vpW) * 100}%`;
            box.style.top = `${(r.y / vpH) * 100}%`;
            box.style.width = `${(r.w / vpW) * 100}%`;
            box.style.height = `${(r.h / vpH) * 100}%`;
            box.dataset.elId = el.id;
            box.setAttribute('aria-label', `${el.tag} ${el.text || el.selector}`);
            box.innerHTML = `<span class="plan-live-el-dim">${esc(el.tag)} · ${Math.round(r.w)}x${Math.round(r.h)}</span>`;
            box.onmouseenter = () => {
                if (!studioState.inspect && !studioState.pinMode) return;
                hoveredElement = el;
                renderInspector();
            };
            box.onmouseleave = () => {
                if (hoveredElement === el) {
                    hoveredElement = null;
                    renderInspector();
                }
            };
            box.onclick = (ev) => {
                ev.stopPropagation();
                selectedElement = el;
                overlayEl.querySelectorAll('.plan-live-el-box.is-selected').forEach((b) => b.classList.remove('is-selected'));
                box.classList.add('is-selected');
                renderInspector();
                emitSelectionContext();
                if (studioState.pinMode) {
                    const hostRect = overlayEl.getBoundingClientRect();
                    const xPct = ((ev.clientX - hostRect.left) / Math.max(1, hostRect.width)) * 100;
                    const yPct = ((ev.clientY - hostRect.top) / Math.max(1, hostRect.height)) * 100;
                    addPinAt({ x_pct: xPct, y_pct: yPct, element: el, container: overlayEl.parentElement });
                }
            };
            overlayEl.appendChild(box);
        }
    };

    const fitLiveIframes = () => {
        stageEl.querySelectorAll('.plan-live-frame-shell').forEach((shell) => {
            const iframe = shell.querySelector('iframe.plan-live-iframe');
            if (!iframe) return;
            const naturalW = Number(shell.dataset.naturalWidth || 1440);
            const availW = Math.max(240, shell.clientWidth);
            const availH = Math.max(360, shell.clientHeight);
            const scale = Math.min(1, availW / naturalW);
            iframe.style.width = `${naturalW}px`;
            iframe.style.height = `${Math.max(availH, Math.round(availH / Math.max(0.2, scale)))}px`;
            iframe.style.transform = scale < 0.999 ? `scale(${scale.toFixed(4)})` : '';
            iframe.style.transformOrigin = 'top left';
        });
    };

    const buildPane = (kind) => {
        const isPhone = kind === 'phone';
        const pane = document.createElement('div');
        pane.className = `plan-live-pane is-${kind}`;
        if (studioState.sourceMode === 'live' && canLive) {
            const naturalW = isPhone ? 390 : 1440;
            pane.innerHTML = `
                ${studioState.viewport === 'split' ? `<div class="plan-live-pane-pill">${isPhone ? 'Phone · 390px' : 'Desktop · 1440px'}</div>` : ''}
                <div class="plan-live-frame-shell" data-natural-width="${naturalW}">
                    <iframe class="plan-live-iframe" src="${esc(liveProxyUrl)}" title="${esc(pageLabel || 'Live preview')} (${kind})" referrerpolicy="no-referrer"></iframe>
                    ${!isPhone ? '<div class="plan-live-pins-layer"></div>' : ''}
                </div>
            `;
            const frame = pane.querySelector('iframe.plan-live-iframe');
            frame.addEventListener('load', () => {
                syncBridgeMode();
                fitLiveIframes();
            });
            return pane;
        }

        // Snapshot mode (offline or user-selected): high-DPI screenshot filling viewport with DOM box overlay.
        const imgSrc = isPhone ? withCache(afterPhoneShotUrl || afterShotUrl) : withCache(afterShotUrl);
        if (!imgSrc) {
            pane.innerHTML = `<div class="plan-live-empty">
                <p>No live server or captured snapshot for <strong>${esc(pageLabel || route || 'this page')}</strong> yet.</p>
                <p class="plan-empty-hint">Start the project dev server for live inspection, or click Refresh to capture a snapshot.</p>
            </div>`;
            return pane;
        }
        pane.innerHTML = `
            ${studioState.viewport === 'split' ? `<div class="plan-live-pane-pill">${isPhone ? 'Phone · 390px' : 'Desktop · 1440px'}</div>` : ''}
            <div class="plan-live-shot-wrap${isPhone ? ' is-phone' : ''}">
                <img class="plan-live-shot-img" src="${esc(imgSrc)}" alt="${esc(pageLabel || 'Page snapshot')}">
                ${!isPhone ? '<div class="plan-live-el-overlay" aria-label="Interactive element overlay"></div><div class="plan-live-pins-layer"></div>' : ''}
            </div>
        `;
        const wrap = pane.querySelector('.plan-live-shot-wrap');
        const overlay = pane.querySelector('.plan-live-el-overlay');
        if (overlay) {
            renderSnapshotOverlay(overlay);
            wrap.addEventListener('click', (ev) => {
                if (!studioState.pinMode) return;
                if (ev.target.closest('.plan-live-pin-badge, .plan-live-pin-popover')) return;
                const rect = wrap.getBoundingClientRect();
                const xPct = ((ev.clientX - rect.left) / Math.max(1, rect.width)) * 100;
                const yPct = ((ev.clientY - rect.top) / Math.max(1, rect.height)) * 100;
                addPinAt({ x_pct: xPct, y_pct: yPct, element: selectedElement, container: wrap });
            });
        }
        return pane;
    };

    const buildDiffView = () => {
        const isPhone = studioState.viewport === 'phone';
        const beforeSrc = withCache(isPhone ? `${beforeUrlState}${beforeUrlState.includes('?') ? '&' : '?'}phone=1` : beforeUrlState);
        const afterSrc = withCache(isPhone ? (afterPhoneShotUrl || afterShotUrl) : afterShotUrl);
        const wrap = document.createElement('div');
        wrap.className = 'plan-diff-stage';
        wrap.innerHTML = `
            <div class="plan-diff-bar" role="toolbar" aria-label="Before and after diff controls">
                <span class="plan-diff-title">Before / After wipe comparison</span>
                <div class="plan-diff-actions">
                    <button type="button" class="header-button primary plan-live-action-btn" data-diff-keep title="Accept the new screenshot and clear the archived Before snapshot">Keep</button>
                    <button type="button" class="header-button plan-live-action-btn" data-diff-exit title="Return to live studio view">Exit diff</button>
                </div>
            </div>
            <div class="plan-diff-scroll">
                <div class="plan-diff-wipe${isPhone ? ' is-phone' : ''}" data-diff-wipe>
                    <img class="plan-diff-img plan-diff-after" src="${esc(afterSrc)}" alt="After screenshot" draggable="false">
                    <div class="plan-diff-before-layer" style="clip-path: inset(0 ${100 - splitPct}% 0 0);">
                        <img class="plan-diff-img plan-diff-before" src="${esc(beforeSrc)}" alt="Before screenshot" draggable="false">
                    </div>
                    <span class="plan-diff-pill is-before">Before</span>
                    <span class="plan-diff-pill is-after">After</span>
                    <div class="plan-diff-divider" role="slider" tabindex="0"
                        aria-label="Before and after wipe divider"
                        aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(splitPct)}"
                        style="left: ${splitPct}%;">
                        <span class="plan-diff-handle" aria-hidden="true">↔</span>
                    </div>
                </div>
            </div>
        `;
        const wipeEl = wrap.querySelector('[data-diff-wipe]');
        const beforeLayer = wrap.querySelector('.plan-diff-before-layer');
        const divider = wrap.querySelector('.plan-diff-divider');
        const setSplit = (pct) => {
            splitPct = Math.max(0, Math.min(100, Math.round(pct * 10) / 10));
            beforeLayer.style.clipPath = `inset(0 ${100 - splitPct}% 0 0)`;
            divider.style.left = `${splitPct}%`;
            divider.setAttribute('aria-valuenow', String(Math.round(splitPct)));
        };
        const updateFromPointer = (ev) => {
            const rect = wipeEl.getBoundingClientRect();
            if (!rect.width) return;
            const pct = ((ev.clientX - rect.left) / rect.width) * 100;
            setSplit(pct);
        };
        let dragging = false;
        divider.addEventListener('pointerdown', (ev) => {
            dragging = true;
            divider.setPointerCapture?.(ev.pointerId);
            updateFromPointer(ev);
        });
        divider.addEventListener('pointermove', (ev) => {
            if (dragging) updateFromPointer(ev);
        });
        divider.addEventListener('pointerup', () => { dragging = false; });
        divider.addEventListener('pointercancel', () => { dragging = false; });
        wipeEl.addEventListener('pointerdown', (ev) => {
            if (ev.target.closest('.plan-diff-divider')) return;
            dragging = true;
            divider.setPointerCapture?.(ev.pointerId);
            updateFromPointer(ev);
        });
        divider.addEventListener('keydown', (ev) => {
            const step = ev.shiftKey ? 10 : 2;
            if (ev.key === 'ArrowLeft') { ev.preventDefault(); setSplit(splitPct - step); }
            else if (ev.key === 'ArrowRight') { ev.preventDefault(); setSplit(splitPct + step); }
            else if (ev.key === 'Home') { ev.preventDefault(); setSplit(0); }
            else if (ev.key === 'End') { ev.preventDefault(); setSplit(100); }
        });
        wrap.querySelector('[data-diff-exit]').onclick = () => {
            diffMode = false;
            syncDiffButtons();
            renderStage();
        };
        wrap.querySelector('[data-diff-keep]').onclick = async (ev) => {
            const btn = ev.currentTarget;
            btn.disabled = true;
            try {
                await api(`/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(screenId)}/before`, {
                    method: 'DELETE',
                });
                beforeUrlState = '';
                diffMode = false;
                showPostTurnNudge = false;
                syncDiffButtons();
                renderStage();
                onDiffCleared?.();
                toast?.('Accepted new screenshot and cleared Before snapshot.', 'success');
            } catch (err) {
                toast?.(err?.message || 'Could not clear Before snapshot.', 'error');
                btn.disabled = false;
            }
        };
        return wrap;
    };

    const renderStage = () => {
        closePinPopover();
        stageEl.dataset.viewport = studioState.viewport;
        stageEl.dataset.source = diffMode && beforeUrlState ? 'diff' : studioState.sourceMode;
        stageEl.innerHTML = '';
        if (diffMode && beforeUrlState && afterShotUrl) {
            stageEl.append(buildDiffView());
            syncDiffButtons();
            return;
        }
        if (studioState.viewport === 'split') {
            stageEl.append(buildPane('desktop'), buildPane('phone'));
        } else if (studioState.viewport === 'phone') {
            stageEl.append(buildPane('phone'));
        } else {
            stageEl.append(buildPane('desktop'));
        }
        renderPinsOverlay();
        syncBridgeMode();
        syncDiffButtons();
        requestAnimationFrame(fitLiveIframes);
    };

    const triggerDiffRecapture = async () => {
        if (!canDiffCapture) return;
        if (diffRecaptureBtn) {
            diffRecaptureBtn.disabled = true;
            diffRecaptureBtn.textContent = 'Capturing...';
        }
        try {
            const res = await api(
                `/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(screenId)}/diff-recapture`,
                { method: 'POST', body: { route, lane } },
            );
            cacheStamp = Date.now();
            showPostTurnNudge = false;
            if (res?.after_url) afterShotUrl = res.after_url;
            if (Array.isArray(res?.elements)) {
                elementMap = { ...elementMap, elements: res.elements };
                updateMeta();
            }
            if (res?.before_available && res?.before_url) {
                beforeUrlState = res.before_url;
                diffMode = true;
                toast?.('Recaptured page. Drag the divider to compare Before and After.', 'success');
            } else {
                beforeUrlState = '';
                diffMode = false;
                toast?.(res?.reason || 'Recaptured page (no previous screenshot to diff against).', 'info');
            }
            syncDiffButtons();
            renderStage();
        } catch (err) {
            toast?.(err?.message || 'Could not recapture page for diff.', 'error');
        } finally {
            if (diffRecaptureBtn && diffRecaptureBtn.isConnected) {
                diffRecaptureBtn.disabled = false;
                syncDiffButtons();
            }
        }
    };

    // Listen for postMessage from live-inspector-bridge.js
    const onWindowMessage = (ev) => {
        if (!rootEl.isConnected) {
            window.removeEventListener('message', onWindowMessage);
            return;
        }
        const msg = ev?.data;
        if (!msg || typeof msg !== 'object') return;
        if (msg.type === 'decisions-inspector-ready') {
            syncBridgeMode();
        } else if (msg.type === 'decisions-element-select' && msg.element) {
            const hint = findSourceHintForElement(msg.element);
            selectedElement = hint ? { ...msg.element, source_hint: hint } : msg.element;
            renderInspector();
            emitSelectionContext();
            if (msg.pinMode || studioState.pinMode) {
                const primaryShell = stageEl.querySelector('.plan-live-pane.is-desktop .plan-live-frame-shell') || stageEl.querySelector('.plan-live-frame-shell');
                addPinAt({
                    x_pct: msg.x_pct ?? 50,
                    y_pct: msg.y_pct ?? 30,
                    element: selectedElement,
                    container: primaryShell || stageEl,
                });
            }
        }
    };
    window.addEventListener('message', onWindowMessage);

    // Wire source toggle
    rootEl.querySelectorAll('[data-live-source]').forEach((btn) => {
        btn.onclick = () => {
            studioState.sourceMode = btn.dataset.liveSource;
            rootEl.querySelectorAll('[data-live-source]').forEach((b) => b.setAttribute('aria-pressed', String(b === btn)));
            renderStage();
        };
    });

    // Wire recapture
    const recaptureBtn = rootEl.querySelector('[data-live-recapture]');
    if (recaptureBtn && onRecapture) {
        recaptureBtn.onclick = () => onRecapture(recaptureBtn);
    }

    if (diffToggleBtn) {
        diffToggleBtn.onclick = () => {
            if (!beforeUrlState) return;
            diffMode = !diffMode;
            syncDiffButtons();
            renderStage();
        };
    }

    if (diffRecaptureBtn) {
        diffRecaptureBtn.onclick = () => triggerDiffRecapture();
    }

    // Wire Pin note button on inspector strip
    pinActionBtn.onclick = () => {
        const anchor = stageEl.querySelector('.plan-live-shot-wrap') || stageEl.querySelector('.plan-live-frame-shell') || stageEl;
        const vpW = Math.max(1, Number(elementMap.viewport?.width || 1440));
        const vpH = Math.max(1, Number(elementMap.viewport?.height || 900));
        const xPct = selectedElement?.rect ? ((selectedElement.rect.x + selectedElement.rect.w / 2) / vpW) * 100 : 50;
        const yPct = selectedElement?.rect ? ((selectedElement.rect.y + selectedElement.rect.h / 2) / vpH) * 100 : 25;
        addPinAt({ x_pct: xPct, y_pct: yPct, element: selectedElement, container: anchor });
    };

    // Wire Send to Agent button
    sendActionBtn.onclick = () => {
        const detail = emitSelectionContext();
        if (onSendToAgent) onSendToAgent(detail);
    };

    // Resize observer for smooth full-bleed scaling
    if (typeof ResizeObserver !== 'undefined') {
        resizeObserver = new ResizeObserver(() => {
            if (!rootEl.isConnected) {
                resizeObserver?.disconnect();
                return;
            }
            fitLiveIframes();
        });
        resizeObserver.observe(stageEl);
    }

    const selectElementFromSceneNode = (node) => {
        if (!node) return;
        const selector = node.provenance?.selector || '';
        const matched = (elementMap.elements || []).find((el) =>
            (node.id && el.id === node.id) || (selector && el.selector === selector)
        );
        selectedElement = matched || {
            id: node.id || '',
            selector,
            tag: node.provenance?.tag || String(node.type || 'node').toLowerCase(),
            role: node.provenance?.role || '',
            text: node.characters || node.name || '',
            rect: { x: node.x || 0, y: node.y || 0, w: node.width || 0, h: node.height || 0 },
            styles: {},
            source_hint: node.provenance?.source_hint || {},
        };
        stageEl.querySelectorAll('.plan-live-el-box.is-selected').forEach((b) => b.classList.remove('is-selected'));
        if (selectedElement.id) {
            const box = stageEl.querySelector(`.plan-live-el-box[data-el-id="${CSS.escape(String(selectedElement.id))}"]`);
            if (box) {
                box.classList.add('is-selected');
                box.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
            }
        }
        renderInspector();
        emitSelectionContext();
        renderTokensDrawer();
    };

    const renderSceneTreeNodes = (node, depth = 0, out = []) => {
        if (!node || typeof node !== 'object') return out;
        out.push({ node, depth });
        if (Array.isArray(node.children)) {
            for (const child of node.children) {
                renderSceneTreeNodes(child, depth + 1, out);
            }
        }
        return out;
    };

    const renderTokensDrawer = () => {
        if (!tokensDrawerEl) return;
        tokensDrawerEl.hidden = !tokensDrawerOpen;
        if (penTokensToggleBtn) {
            penTokensToggleBtn.setAttribute('aria-pressed', String(Boolean(tokensDrawerOpen)));
        }
        if (!tokensDrawerOpen) return;

        if (!sceneStatus || !sceneStatus.exists) {
            tokensDrawerEl.innerHTML = `<div class="plan-pen-drawer-head">
                <strong>OpenPencil Scene</strong>
                <button type="button" class="plan-live-pin-close" data-pen-drawer-close aria-label="Close tokens drawer">×</button>
            </div>
            <div class="plan-pen-drawer-empty">
                <p>No .pen scene exported for this page yet.</p>
                <button type="button" class="header-button primary plan-live-action-btn" data-pen-drawer-export>Export .pen now</button>
            </div>`;
            tokensDrawerEl.querySelector('[data-pen-drawer-close]').onclick = () => {
                tokensDrawerOpen = false;
                renderTokensDrawer();
            };
            tokensDrawerEl.querySelector('[data-pen-drawer-export]').onclick = () => triggerExportScene();
            return;
        }

        const tokens = sceneStatus.design_tokens || {};
        const colors = Array.isArray(tokens.colors) ? tokens.colors : [];
        const fontSizes = Array.isArray(tokens.font_sizes) ? tokens.font_sizes : [];
        const spacing = Array.isArray(tokens.spacing) ? tokens.spacing : [];
        const radii = Array.isArray(tokens.radii) ? tokens.radii : [];
        const flatTree = sceneStatus.root_frame ? renderSceneTreeNodes(sceneStatus.root_frame, 0, []) : [];
        const nodeLookup = new Map();

        const treeHtml = flatTree.map(({ node, depth }, idx) => {
            const key = `n-${idx}`;
            nodeLookup.set(key, node);
            const isSel = selectedElement && (
                (node.id && selectedElement.id === node.id)
                || (node.provenance?.selector && selectedElement.selector === node.provenance.selector)
            );
            const typeTag = String(node.type || 'NODE').slice(0, 4);
            return `<button type="button" class="plan-pen-tree-row${isSel ? ' is-selected' : ''}"
                data-pen-node-key="${key}"
                style="padding-left:${8 + Math.min(depth, 6) * 12}px"
                title="${esc(node.provenance?.selector || node.name || '')}">
                <span class="plan-pen-node-type">${esc(typeTag)}</span>
                <span class="plan-pen-node-name">${esc(node.name || node.id || 'Node')}</span>
            </button>`;
        }).join('');

        tokensDrawerEl.innerHTML = `<div class="plan-pen-drawer-head">
            <div class="plan-pen-drawer-meta">
                <strong>${esc(sceneStatus.scene_path || `${screenId}.pen`)}</strong>
                <span>${Number(sceneStatus.node_count || 0)} nodes · ${Number(sceneStatus.token_count || 0)} tokens</span>
            </div>
            <button type="button" class="plan-live-pin-close" data-pen-drawer-close aria-label="Close tokens drawer">×</button>
        </div>
        <div class="plan-pen-drawer-body">
            <div class="plan-pen-section">
                <div class="plan-pen-section-title">Design Tokens</div>
                ${colors.length ? `<div class="plan-pen-swatches">${colors.map((c) => `<span class="plan-pen-swatch" title="${esc(c)}"><i style="background:${esc(c)}"></i><code>${esc(c)}</code></span>`).join('')}</div>` : '<span class="plan-pen-none">No color tokens</span>'}
                ${fontSizes.length ? `<div class="plan-pen-chip-row"><span class="plan-pen-chip-label">Type</span>${fontSizes.map((v) => `<span class="plan-pen-chip">${esc(v)}</span>`).join('')}</div>` : ''}
                ${spacing.length ? `<div class="plan-pen-chip-row"><span class="plan-pen-chip-label">Space</span>${spacing.map((v) => `<span class="plan-pen-chip">${esc(v)}</span>`).join('')}</div>` : ''}
                ${radii.length ? `<div class="plan-pen-chip-row"><span class="plan-pen-chip-label">Radius</span>${radii.map((v) => `<span class="plan-pen-chip">${esc(v)}</span>`).join('')}</div>` : ''}
            </div>
            <div class="plan-pen-section">
                <div class="plan-pen-section-title">Compiled Scene Tree (${flatTree.length})</div>
                <div class="plan-pen-tree">${treeHtml || '<span class="plan-pen-none">Empty scene</span>'}</div>
            </div>
        </div>`;

        tokensDrawerEl.querySelector('[data-pen-drawer-close]').onclick = () => {
            tokensDrawerOpen = false;
            renderTokensDrawer();
        };
        tokensDrawerEl.querySelectorAll('[data-pen-node-key]').forEach((btn) => {
            btn.onclick = () => {
                const node = nodeLookup.get(btn.dataset.penNodeKey);
                if (node) selectElementFromSceneNode(node);
            };
        });
    };

    const triggerExportScene = async () => {
        if (!canOpenPencil) return;
        if (penExportBtn) {
            penExportBtn.disabled = true;
            penExportBtn.textContent = 'Exporting...';
        }
        try {
            const res = await api(
                `/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(screenId)}/export-scene`,
                {
                    method: 'POST',
                    body: {
                        label: pageLabel,
                        route,
                        source_file: elementMap.source_file || '',
                    },
                },
            );
            const doc = res?.scene?.document || {};
            const rootFrame = doc.pages?.[0]?.frames?.[0] || null;
            sceneStatus = {
                exists: true,
                scene_path: res?.scene_path || '',
                exported_at: res?.exported_at || '',
                node_count: Number(res?.node_count || 0),
                token_count: Number(res?.token_count || 0),
                has_unsynced_changes: false,
                design_tokens: doc.design_tokens || { colors: [], font_sizes: [], spacing: [], radii: [] },
                root_frame: rootFrame,
            };
            const msg = `Saved ${sceneStatus.scene_path} (${sceneStatus.node_count} nodes, ${sceneStatus.token_count} tokens)`;
            showPenNotice(msg);
            toast?.(msg, 'success');
            if (tokensDrawerOpen) renderTokensDrawer();
        } catch (err) {
            toast?.(err?.message || 'Could not export .pen scene.', 'error');
        } finally {
            if (penExportBtn && penExportBtn.isConnected) {
                penExportBtn.disabled = false;
                penExportBtn.textContent = 'Export .pen';
            }
        }
    };

    const openSceneEditor = async () => {
        if (!canOpenPencil || !api || !penEditorHost) return;
        if (!penEditorHost.hidden) return;
        penEditorHost.hidden = false;
        // Keep the editor scoped inside the workspace pane so the right-hand Plan chat remains usable alongside the inspector.
        penEditorHost.style.cssText = 'position:absolute;inset:0;z-index:40;background:#0f1220;display:flex;flex-direction:column';
        penEditorHost.innerHTML = '<div style="padding:24px;color:#e8ebf5">Loading page scene…</div>';
        const sceneFetch = async (url, options = {}) => {
            const path = String(url).replace(/^\/api/, '');
            try {
                let body = options.body;
                if (typeof body === 'string') { try { body = JSON.parse(body); } catch { body = undefined; } }
                const data = await api(path, { method: options.method || 'GET', body });
                return { ok: true, status: 200, json: async () => data };
            } catch (error) {
                return {
                    ok: false,
                    status: Number(error?.status || 500),
                    json: async () => ({ detail: error?.message || 'Request failed.', ...(error?.data || {}) }),
                };
            }
        };
        try {
            const sceneApi = createSceneEditorApi({ baseUrl: '/api', workspaceId, screenId, fetchImpl: sceneFetch });
            const loaded = await sceneApi.loadScene();
            selectedSceneRev = {
                revision: Number(loaded.revision || 1),
                digest: loaded.digest || '',
                scene_path: loaded.scene_path || '',
            };
            let tokens = sceneStatus?.design_tokens || {};
            if (!sceneStatus?.design_tokens) {
                try { const st = await api(`/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(screenId)}/scene`); tokens = st?.design_tokens || tokens; } catch {}
            }
            penEditorHost.innerHTML = '';
            mountOpenPencilEditor(penEditorHost, {
                scene: loaded.scene,
                revision: loaded.revision,
                tokens,
                api: sceneApi,
                onSaved: async (_savedScene, savedRevision, savedRes) => {
                    selectedSceneRev = {
                        revision: Number(savedRes?.revision || savedRevision || selectedSceneRev?.revision || 1),
                        digest: savedRes?.digest || selectedSceneRev?.digest || '',
                        scene_path: savedRes?.scene_path || selectedSceneRev?.scene_path || '',
                    };
                    showPenNotice(`Page scene saved · rev ${selectedSceneRev?.revision || ''}`.trim());
                    rootEl.dispatchEvent(new CustomEvent('decisions:scene-revision-changed', {
                        bubbles: true,
                        detail: { workspaceId, screenId, ...selectedSceneRev },
                    }));
                    emitSelectionContext();
                    try {
                        const st = await api(`/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(screenId)}/scene`);
                        sceneStatus = st;
                        if (tokensDrawerOpen) renderTokensDrawer();
                    } catch {}
                },
                onClose: () => {
                    penEditorHost.hidden = true;
                    penEditorHost.innerHTML = '';
                    penEditorHost.style.cssText = '';
                    penEditBtn?.focus?.();
                },
            });
        } catch (err) {
            penEditorHost.innerHTML = `<div style="padding:24px;color:#fca5a5">${esc(err?.message || 'Could not open the page editor.')} <button type="button" class="header-button" data-pen-editor-close>Close</button></div>`;
            penEditorHost.querySelector('[data-pen-editor-close]')?.addEventListener('click', () => {
                penEditorHost.hidden = true;
                penEditorHost.innerHTML = '';
                penEditorHost.style.cssText = '';
            });
        }
    };

    const triggerSceneDiff = async () => {
        if (!canOpenPencil) return;
        if (penDiffBtn) {
            penDiffBtn.disabled = true;
            penDiffBtn.textContent = 'Diffing...';
        }
        try {
            const res = await api(
                `/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(screenId)}/scene-diff`,
                { method: 'POST', body: {} },
            );
            if (res?.has_changes && res?.diff) {
                emitSelectionContext({
                    scene_diff: res.diff,
                    agent_prompt: res.agent_prompt || '',
                });
                const summary = `Attached .pen diff (${res.total_changes} edits: ${res.summary})`;
                showPenNotice(summary);
                toast?.(summary, 'success');
            } else {
                showPenNotice('No edits in .pen yet');
            }
        } catch (err) {
            const msg = err?.message || 'Could not diff .pen scene.';
            showPenNotice(msg);
            toast?.(msg, 'error');
        } finally {
            if (penDiffBtn && penDiffBtn.isConnected) {
                penDiffBtn.disabled = false;
                penDiffBtn.textContent = 'Sync .pen diff';
            }
        }
    };

    if (penExportBtn) penExportBtn.onclick = () => triggerExportScene();
    if (penEditBtn) penEditBtn.onclick = () => openSceneEditor();
    if (penDiffBtn) penDiffBtn.onclick = () => triggerSceneDiff();
    if (penTokensToggleBtn) {
        penTokensToggleBtn.onclick = () => {
            tokensDrawerOpen = !tokensDrawerOpen;
            renderTokensDrawer();
        };
    }

    // Initial render + async load of elements.json, pins.json, and scene status
    renderStage();
    renderInspector();

    if (workspaceId && screenId && api) {
        Promise.allSettled([
            api(`/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(screenId)}/elements`),
            api(`/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(screenId)}/pins`),
            api(`/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(screenId)}/scene`),
        ]).then(([elRes, pinRes, sceneRes]) => {
            if (!rootEl.isConnected) return;
            if (elRes.status === 'fulfilled' && elRes.value && Array.isArray(elRes.value.elements)) {
                elementMap = elRes.value;
                stageEl.querySelectorAll('.plan-live-el-overlay').forEach(renderSnapshotOverlay);
            }
            if (pinRes.status === 'fulfilled' && Array.isArray(pinRes.value?.pins)) {
                pins = pinRes.value.pins;
                renderPinsOverlay();
                if (pins.length) emitSelectionContext();
            }
            if (sceneRes.status === 'fulfilled' && sceneRes.value && typeof sceneRes.value === 'object') {
                sceneStatus = sceneRes.value;
                if (tokensDrawerOpen) renderTokensDrawer();
            }
            updateMeta();
            renderInspector();
        });
    }

    return {
        setViewport(vp) {
            studioState.viewport = vp;
            renderStage();
        },
        setInspect(on) {
            studioState.inspect = Boolean(on);
            syncBridgeMode();
            renderInspector();
        },
        setPinMode(on) {
            studioState.pinMode = Boolean(on);
            syncBridgeMode();
            renderInspector();
        },
        triggerDiffRecapture,
        notifyAgentTurnComplete() {
            showPostTurnNudge = true;
            syncDiffButtons();
        },
        destroy() {
            if (penNoticeTimer) clearTimeout(penNoticeTimer);
            window.removeEventListener('message', onWindowMessage);
            resizeObserver?.disconnect();
        },
    };
}
