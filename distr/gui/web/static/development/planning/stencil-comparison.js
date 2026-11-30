const metadataLine = /^<!-- stencil-comparison: (.+) -->$/m;
const views = [
    ['desktop', 'themed', 'Desktop · Themed'],
    ['phone', 'themed', 'Phone · Themed'],
    ['desktop', 'scored', 'Desktop · Scored outline'],
    ['phone', 'scored', 'Phone · Scored outline'],
];

export function mountStencilComparison(toolbar, description, workspaceId, root) {
    const match = metadataLine.exec(description);
    if (!match) return;

    let evidence;
    try {
        evidence = JSON.parse(match[1]);
    } catch {
        return;
    }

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
        image.addEventListener('error', () => { image.hidden = true; imageError.hidden = false; });
        function showCapture() {
            const { variant, label, url } = captures[Number(chooser.value)];
            const outline = variant === 'themed' ? 'Themed stencil' : 'Scored outline';
            dialog.querySelector('[data-outline]').textContent = outline;
            dialog.querySelector('a').href = url;
            image.hidden = false;
            imageError.hidden = true;
            image.alt = `${label}. Rendered page on the left and ${outline.toLowerCase()} on the right.`;
            image.src = url;
            imageBox.scrollTop = 0;
        }
        chooser.addEventListener('change', showCapture);
        dialog.addEventListener('close', () => {
            dialog.remove();
            if (compare.isConnected) compare.focus();
            else root.querySelector('[data-compare-captures]')?.focus();
        }, { once: true });
        showCapture();
        root.append(dialog);
        dialog.showModal();
    });
}
