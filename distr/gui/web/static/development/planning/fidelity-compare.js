// Optional, read-only inspection from the existing page's Compare tab.
export async function inspectPair(host, load, project, route, imageUrl) {
    const dialog = document.createElement('dialog');
    dialog.className = 'plan-fidelity';
    dialog.setAttribute('aria-label','Pencil comparison');
    dialog.innerHTML = '<header><strong>Pencil comparison</strong><button class="header-button" type="button">Close</button></header><p role="status">Loading saved evidence...</p><section></section>';
    host.append(dialog);
    dialog.querySelector('button').onclick = () => dialog.close();
    dialog.onclose = () => dialog.remove();
    dialog.showModal();
    const status = dialog.querySelector('p');
    const area = dialog.querySelector('section');
    try {
        const data = await load();
        if (!dialog.open) return;
        if (data.project !== project) throw Error();
        const page = data.pages.find(p => p.route === route) ||
            data.pages.find(p => p.aliases.includes(route));
        if (!page?.variants.length) {
            status.textContent = 'No saved reference for this page.';
            return;
        }
        const select = document.createElement('select');
        select.setAttribute('aria-label','Role, state and viewport');
        for (const v of page.variants)
            select.add(new Option([v.role,v.state,v.viewport].join(' · ')));
        select.selectedIndex = Math.max(0, page.variants.findIndex(v => v.capture && v.outline &&
            v.viewport === (innerWidth < 720 ? 'phone' : 'desktop')));
        dialog.querySelector('header').insertBefore(select,dialog.querySelector('button'));
        function show() {
            const v = page.variants[select.selectedIndex];
            area.replaceChildren();
            if (!v.capture || !v.outline || v.synthetic || v.capture === v.outline) {
                status.textContent = 'Comparison unavailable · '+(v.reason || v.status !== 'verified' && v.status || 'Missing independent pair');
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
            Promise.all([capture.decode(),scene.decode()]).then(() => {
                if (capture.naturalWidth !== width || scene.naturalWidth !== width ||
                    capture.naturalHeight !== scene.naturalHeight) throw Error();
            }).catch(() => {
                if (!capture.isConnected) return;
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
        status.textContent = 'Saved comparison unavailable.';
    }
}
