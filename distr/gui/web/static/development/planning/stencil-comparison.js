const metadataLine = /^<!-- stencil-comparison: (.+) -->$/m;
const COMPARE_TIMEOUT_MS = 12000;
const views = [
    ['desktop', 'themed', 'Desktop · Themed'],
    ['phone', 'themed', 'Phone · Themed'],
    ['desktop', 'scored', 'Desktop · Scored outline'],
    ['phone', 'scored', 'Phone · Scored outline'],
];

function abortError() {
    const error = new Error('Aborted');
    error.name = 'AbortError';
    return error;
}

// Wait for one capture image with a hard deadline so a missing or stalled
// attachment can never leave the comparison dialog blank.
export function loadCaptureImage(image, url, { timeoutMs = COMPARE_TIMEOUT_MS, signal } = {}) {
    return new Promise((resolve, reject) => {
        const error = new Error('Capture unavailable.');
        if (signal?.aborted) return reject(abortError());
        if (!url) return reject(error);
        const ms = Number(timeoutMs) > 0 ? Number(timeoutMs) : COMPARE_TIMEOUT_MS;
        let settled = false;
        const cleanup = () => {
            clearTimeout(timer);
            image.removeEventListener('load', onLoad);
            image.removeEventListener('error', onError);
            signal?.removeEventListener('abort', onAbort);
        };
        const finish = (fn, value) => {
            if (settled) return;
            settled = true;
            cleanup();
            fn(value);
        };
        const onLoad = () => finish(resolve);
        const onError = () => finish(reject, error);
        const onAbort = () => finish(reject, abortError());
        const timer = setTimeout(() => {
            const timedOut = new Error('Capture timed out.');
            timedOut.name = 'TimeoutError';
            finish(reject, timedOut);
        }, ms);
        image.addEventListener('load', onLoad);
        image.addEventListener('error', onError);
        signal?.addEventListener('abort', onAbort, { once: true });
        try {
            image.src = url;
        } catch (err) {
            finish(reject, err);
        }
    });
}

export function mountStencilComparison(toolbar, description, workspaceId, root, options = {}) {
    const match = metadataLine.exec(description);
    if (!match) return;

    let evidence;
    try {
        evidence = JSON.parse(match[1]);
    } catch {
        return;
    }

    const timeoutMs = Number(options.timeoutMs) > 0 ? Number(options.timeoutMs) : COMPARE_TIMEOUT_MS;
    const captures = views.flatMap(([viewport, variant, label]) => {
        const id = evidence?.[viewport]?.[variant];
        if (!Number.isSafeInteger(id) || id < 1) return [];
        const url = `/api/workflows/studio/plan-workspaces/${workspaceId}/attachments/${id}`;
        return [{ variant, label, url }];
    });
    if (!captures.length) return;

    const compare = document.createElement('button');
    compare.type = 'button';
    compare.dataset.compareCaptures = '';
    compare.textContent = 'Compare captures';
    toolbar.append(compare);
    compare.addEventListener('click', () => {
        const dialog = document.createElement('dialog');
        dialog.className = 'plan-stencil-comparison';
        dialog.setAttribute('aria-label', 'Stencil comparison');
        dialog.innerHTML = `
            <header>
                <div><h2>Stencil comparison</h2><p data-scores></p></div>
                <form method="dialog"><button>Close</button></form>
                <div class="plan-stencil-comparison-controls">
                    <label>Capture <select autofocus></select></label>
                    <a target="_blank" rel="noopener">Open full size</a>
                </div>
                <div class="plan-stencil-comparison-labels"><span>Rendered page</span><span data-outline></span></div>
            </header>
            <div class="plan-stencil-comparison-image"><img><p role="status" hidden>Capture unavailable.</p></div>`;
        const chooser = dialog.querySelector('select');
        captures.forEach(({ label }, index) => chooser.add(new Option(label, String(index))));
        const image = dialog.querySelector('img');
        const imageBox = image.parentElement;
        const imageError = imageBox.querySelector('p');
        const scores = ['desktop', 'phone'].flatMap((viewport) => {
            const score = evidence[viewport]?.layout;
            return Number.isFinite(score) && score >= 0 && score <= 1
                ? [`${viewport === 'desktop' ? 'Desktop' : 'Phone'} ${(score * 100).toFixed(1)}%`] : [];
        });
        dialog.querySelector('[data-scores]').textContent = scores.length ? `Scored outline layout match · ${scores.join(' · ')}` : '';
        let closed = false;
        let activeLoad = null;
        let loadGeneration = 0;
        function showCapture() {
            if (closed) return;
            const { variant, label, url } = captures[Number(chooser.value)];
            const outline = variant === 'themed' ? 'Themed stencil' : 'Scored outline';
            dialog.querySelector('[data-outline]').textContent = outline;
            dialog.querySelector('a').href = url;
            image.hidden = false;
            imageError.hidden = true;
            image.alt = `${label}. Rendered page on the left and ${outline.toLowerCase()} on the right.`;
            imageBox.scrollTop = 0;
            activeLoad?.abort();
            const controller = new AbortController();
            activeLoad = controller;
            const generation = ++loadGeneration;
            loadCaptureImage(image, url, { timeoutMs, signal: controller.signal }).then(() => {
                if (closed || generation !== loadGeneration) return;
                image.hidden = false;
                imageError.hidden = true;
            }).catch((error) => {
                if (closed || generation !== loadGeneration || error?.name === 'AbortError') return;
                image.hidden = true;
                imageError.hidden = false;
                image.removeAttribute?.('src');
            });
        }
        chooser.addEventListener('change', showCapture);
        dialog.addEventListener('close', () => {
            closed = true;
            loadGeneration += 1;
            activeLoad?.abort();
            activeLoad = null;
            image.removeAttribute?.('src');
            dialog.remove();
            if (compare.isConnected) compare.focus();
            else root.querySelector('[data-compare-captures]')?.focus();
        }, { once: true });
        showCapture();
        root.append(dialog);
        dialog.showModal();
    });
}
