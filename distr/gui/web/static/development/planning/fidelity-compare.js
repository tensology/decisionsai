// Optional, read-only inspection from the existing page's Compare tab.
const COMPARE_TIMEOUT_MS = 12000;

function abortError() {
    const error = new Error('Aborted');
    error.name = 'AbortError';
    return error;
}

// Bound any Compare wait and make it cancellable. The task receives an AbortSignal
// that fires on timeout or when the caller's lifecycle signal is aborted.
export function withTimeout(task, ms, signal) {
    if (signal?.aborted) return Promise.reject(abortError());
    const timeoutMs = Number(ms) > 0 ? Number(ms) : COMPARE_TIMEOUT_MS;
    const controller = new AbortController();
    let timer = null;
    let rejectStop;
    const stop = new Promise((_, reject) => { rejectStop = reject; });
    const abort = () => {
        controller.abort();
        rejectStop(abortError());
    };
    signal?.addEventListener('abort', abort, { once: true });
    timer = setTimeout(() => {
        controller.abort();
        const error = new Error('Timed out');
        error.name = 'TimeoutError';
        rejectStop(error);
    }, timeoutMs);
    const run = Promise.resolve().then(() => task(controller.signal));
    return Promise.race([run, stop]).finally(() => {
        clearTimeout(timer);
        signal?.removeEventListener('abort', abort);
    });
}

export function compareVariantReason(v) {
    if (!v.capture || !v.outline || v.synthetic || v.capture === v.outline) {
        return v.reason || v.status !== 'verified' && v.status || 'Missing independent pair';
    }
    if (v.identity_mismatch) return 'Wrong identity';
    if (v.clipping) return 'Clipping detected';
    if (Array.isArray(v.missing_actions) && v.missing_actions.length) return `Missing actions: ${v.missing_actions.join(', ')}`;
    if (Array.isArray(v.misleading_labels) && v.misleading_labels.length) return `Misleading labels: ${v.misleading_labels.join(', ')}`;
    return '';
}

export async function loadCompareEvidence(load, { project, route, timeoutMs = COMPARE_TIMEOUT_MS, signal, isAlive = () => true } = {}) {
    const data = await withTimeout((requestSignal) => load(requestSignal), timeoutMs, signal);
    if (!isAlive()) return { stale: true };
    if (data.project !== project) throw Error();
    const page = data.pages.find(p => p.route === route) ||
        data.pages.find(p => p.aliases.includes(route));
    if (!page?.variants.length) return { status: 'empty', page: null };
    return { status: 'ready', page };
}

export async function verifyCompareImages(capture, scene, width, { timeoutMs = COMPARE_TIMEOUT_MS, signal, isAlive = () => true } = {}) {
    await withTimeout(() => Promise.all([capture.decode(), scene.decode()]), timeoutMs, signal);
    if (!isAlive()) return false;
    if (capture.naturalWidth !== width || scene.naturalWidth !== width ||
        capture.naturalHeight !== scene.naturalHeight) throw Error();
    return true;
}

export async function inspectPair(host, load, project, route, imageUrl, options = {}) {
    const timeoutMs = Number(options.timeoutMs) > 0 ? Number(options.timeoutMs) : COMPARE_TIMEOUT_MS;
    const dialog = document.createElement('dialog');
    dialog.className = 'plan-fidelity';
    dialog.setAttribute('aria-label','Pencil comparison');
    dialog.innerHTML = '<header><strong>Pencil comparison</strong><button class="header-button" type="button">Close</button></header><p role="status">Loading saved evidence...</p><section></section>';
    host.append(dialog);
    const lifecycle = new AbortController();
    let disposed = false;
    let renderGeneration = 0;
    let renderController = null;
    const alive = () => !disposed && dialog.open && dialog.isConnected !== false;
    const cleanup = () => {
        if (disposed) return;
        disposed = true;
        renderGeneration += 1;
        lifecycle.abort();
        renderController?.abort();
        renderController = null;
        dialog.querySelectorAll('img').forEach(img => img.removeAttribute('src'));
    };
    dialog.querySelector('button').onclick = () => dialog.close();
    dialog.addEventListener('close', () => { cleanup(); dialog.remove(); }, { once: true });
    dialog.showModal();
    const status = dialog.querySelector('p');
    const area = dialog.querySelector('section');
    try {
        const evidence = await loadCompareEvidence(load, {
            project, route, timeoutMs, signal: lifecycle.signal, isAlive: alive,
        });
        if (evidence.stale || !alive()) return;
        if (evidence.status === 'empty') {
            status.textContent = 'No saved reference for this page.';
            return;
        }
        const page = evidence.page;
        const select = document.createElement('select');
        select.setAttribute('aria-label','Role, state and viewport');
        for (const v of page.variants)
            select.add(new Option([v.role,v.state,v.viewport].join(' · ')));
        select.selectedIndex = Math.max(0, page.variants.findIndex(v => v.capture && v.outline &&
            v.viewport === (innerWidth < 720 ? 'phone' : 'desktop')));
        dialog.querySelector('header').insertBefore(select,dialog.querySelector('button'));
        function show() {
            if (!alive()) return;
            renderGeneration += 1;
            const generation = renderGeneration;
            renderController?.abort();
            renderController = new AbortController();
            const controller = renderController;
            const v = page.variants[select.selectedIndex];
            area.replaceChildren();
            const unavailable = compareVariantReason(v);
            if (unavailable) {
                status.textContent = 'Comparison unavailable · ' + unavailable;
                return;
            }
            status.textContent = [route, v.fixture && 'Test data', v.warning || 'Unapproved draft'].filter(Boolean).join(' · ');
            area.innerHTML = `<div class="pair-tools">
                <div class="pair-mode-seg" role="group" aria-label="Compare mode">
                    <button type="button" class="header-button" data-cmp-mode="side" aria-pressed="true">Side by side</button>
                    <button type="button" class="header-button" data-cmp-mode="slider" aria-pressed="false">Slider</button>
                    <button type="button" class="header-button" data-cmp-mode="overlay" aria-pressed="false">Overlay</button>
                    <button type="button" class="header-button" data-cmp-mode="diff" aria-pressed="false">Difference</button>
                </div>
                <label class="pair-range" data-cmp-range-wrap hidden><span data-cmp-range-label>Split</span><input type="range" min="0" max="100" value="50" data-cmp-range aria-label="Compare blend or split"></label>
                <button type="button" class="header-button" data-cmp-full aria-pressed="false">Full size</button>
            </div><div class="pair-images"><figure><figcaption>Capture</figcaption><div tabindex="0"><img alt="Browser capture"></div></figure><figure><figcaption>Pencil draft</figcaption><div tabindex="0"><img alt="Pencil draft"></div></figure></div>`;
            const modeBtns = [...area.querySelectorAll('[data-cmp-mode]')];
            const rangeWrap = area.querySelector('[data-cmp-range-wrap]');
            const rangeLabel = area.querySelector('[data-cmp-range-label]');
            const rangeInput = area.querySelector('[data-cmp-range]');
            const full = area.querySelector('[data-cmp-full]');
            const [left, right] = area.querySelectorAll('figure div');
            const [capture, scene] = area.querySelectorAll('img');
            capture.src = imageUrl(v.capture);
            scene.src = imageUrl(v.outline);
            const width = v.viewport === 'phone' ? 390 : 1280;
            area.style.setProperty('--pair-width',width+'px');
            verifyCompareImages(capture, scene, width, {
                timeoutMs,
                signal: controller.signal,
                isAlive: () => alive() && generation === renderGeneration,
            }).catch((error) => {
                if (!alive() || generation !== renderGeneration || error?.name === 'AbortError') return;
                status.textContent = 'Comparison unavailable · Image missing or mismatched dimensions';
                area.replaceChildren();
            });
            let activeMode = 'side';
            for (const [a,b] of [[left,right],[right,left]]) a.onscroll = () => {
                if (activeMode === 'side') b.scrollTo(a.scrollLeft,a.scrollTop);
            };
            const applyMode = (mode) => {
                activeMode = mode;
                area.dataset.compareMode = mode;
                const stacked = mode !== 'side';
                area.classList.toggle('overlaid', stacked);
                modeBtns.forEach(b => b.setAttribute('aria-pressed', String(b.dataset.cmpMode === mode)));
                (stacked ? left : right).append(scene);
                scene.style.opacity = '';
                scene.style.clipPath = '';
                scene.style.mixBlendMode = '';
                rangeWrap.hidden = !(mode === 'slider' || mode === 'overlay');
                if (mode === 'slider') {
                    rangeLabel.textContent = 'Wipe';
                    scene.style.clipPath = `inset(0 ${100 - Number(rangeInput.value)}% 0 0)`;
                } else if (mode === 'overlay') {
                    rangeLabel.textContent = 'Opacity';
                    scene.style.opacity = String(Number(rangeInput.value) / 100);
                } else if (mode === 'diff') {
                    scene.style.mixBlendMode = 'difference';
                }
                left.closest('figure').querySelector('figcaption').textContent = stacked
                    ? `Capture + Pencil (${mode})` : 'Capture';
                right.scrollTo(left.scrollLeft,left.scrollTop);
            };
            modeBtns.forEach(b => { b.onclick = () => applyMode(b.dataset.cmpMode); });
            rangeInput.oninput = () => applyMode(activeMode);
            full.onclick = () => {
                full.setAttribute('aria-pressed',String(area.classList.toggle('actual')));
                left.scrollTo(0,0);
                right.scrollTo(0,0);
            };
        }
        select.onchange = () => { area.className = ''; show(); };
        show();
    } catch {
        if (!alive()) return;
        status.textContent = 'Saved comparison unavailable.';
    }
}
