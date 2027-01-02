export function measuredCompareOptions(screen, thumbnail) {
    const local = ['home', 'orders', 'checkout'].includes(screen) && thumbnail?.comparison === 'local-v1';
    return { screen, widths: local ? [1440, 1024, 1280, 390] : [1280, 390] };
}

// Compare independent captures at native dimensions with the selected saved scene.
export function mountMeasuredCompare(preview, controls, url, artboard, { screen = "orders", widths = [1280, 390] } = {}) {
    preview.innerHTML = `<section class="measured-compare">
        <header><select aria-label="Orders state">
        <option value="populated">Customer · Orders</option><option value="empty">Customer · Empty</option>
        <option value="loading">Customer · Loading</option><option value="failure">Customer · Error</option>
        <option value="denied">Guest · Login</option></select>
        <button data-view="original">Original</button><button data-view="design">Pencil</button>
        <button data-view="built">Built</button><button data-view="overlay">Overlay</button>
        <button data-size>Actual size</button><small role="status"></small></header>
        <div class="measured-scroll"><div class="measured-sheet"></div></div></section>`;
    const root = preview.firstElementChild;
    const select = root.querySelector('select');
    select.setAttribute('aria-label', 'Render state');
    if (screen === 'home' || screen === 'checkout') {
        select.replaceChildren(new Option('Guest · ' + (screen === 'home' ? 'Home' : 'Checkout'), 'populated'));
    }
    if (widths.includes(1024)) {
        const tablet = document.createElement('button');
        tablet.type = 'button';
        tablet.dataset.width = 'tablet';
        tablet.textContent = 'Tablet';
        controls.insertBefore(tablet, controls.querySelector('[data-width=phone]'));
    }
    if (url.endsWith('/order-help')) {
        const select = root.querySelector('select');
        select.setAttribute('aria-label', 'Order help state');
        select.options[0].textContent = 'Customer · Order help';
        select.add(new Option('Customer · Missing', 'missing'));
        root.querySelector('[data-view=original]').hidden = true;
    }
    const sheet = root.querySelector('.measured-sheet');
    const state = root.querySelector('select');
    const status = root.querySelector('small');
    const size = root.querySelector('[data-size]');
    let mode = 'design', full = false, request, width, revision, issue;
    const fit = () => {
        const scale = full ? 1 : Math.min(1, sheet.parentElement.clientWidth/width);
        sheet.style.zoom = String(scale);
        size.textContent = full ? 'Fit' : 'Actual size';
    };
    const show = () => {
        for (const btn of root.querySelectorAll('[data-view]')) btn.setAttribute('aria-pressed',String(btn.dataset.view===mode));
        for (const layer of sheet.children) {
            const visible = mode==='overlay' ? layer.dataset.kind!=='original' : layer.dataset.kind===mode;
            layer.style.visibility = visible && !layer.dataset.failed ? 'visible' : 'hidden';
            layer.style.pointerEvents = visible ? 'auto' : 'none';
            layer.style.opacity = mode==='overlay' && layer.dataset.kind==='built' ? '0.5' : '1';
        }
        status.textContent = revision ? 'Revision '+revision+' · '+width+' px' : 'Loading…';
        const visible = [...sheet.querySelectorAll('img')].filter(img => img.dataset.kind === mode || (mode === 'overlay' && img.dataset.kind === 'built'));
        if (visible.some(img => !img.complete)) status.textContent = 'Loading capture…';
        if (visible.some(img => img.dataset.failed)) status.textContent = 'Matching capture unavailable';
        if (issue) status.textContent = 'Acceptance blocked · ' + issue;
        else if (revision && widths.includes(1024)) {
            const images = [...sheet.querySelectorAll('img')];
            const failed = images.some(img => img.dataset.failed || (img.complete && !img.naturalWidth));
            status.textContent += failed ? ' · Acceptance blocked · capture unavailable'
                : images.length && images.every(img => img.complete) ? ' · Evidence verified' : ' · Checking captures';
        }
        fit();
    };
    async function load() {
        request?.abort();
        const ctrl = request = new AbortController();
        const timer = setTimeout(()=>ctrl.abort(),12000);
        sheet.replaceChildren();
        revision = null;
        issue = '';
        width = artboard.width === 'phone' ? 390 : artboard.width === 'tablet' ? 1024 : widths[0];
        if (state.value !== 'populated' && screen === 'orders' && width !== 390) width = 1280;
        for (const btn of controls.querySelectorAll('[data-width]')) btn.setAttribute('aria-pressed',String(btn.dataset.width===artboard.width));
        const params = '?viewport='+width+'&state='+state.value;
        show();
        try {
            const res = await fetch(url+'/scene-html'+params,{signal:ctrl.signal,cache:'no-store'});
            if (!res.ok) throw Error();
            const data = await res.json();
            if (request!==ctrl || !root.isConnected) return;
            revision=data.revision;
            issue=data.comparison_issue;
            sheet.style.width=width+'px';
            sheet.style.height=data.height+'px';
            const frame=document.createElement('iframe');
            frame.setAttribute('sandbox','');
            frame.title='Saved Pencil design';
            frame.dataset.kind='design';
            frame.srcdoc=data.html;
            sheet.append(frame);
            for (const kind of url.endsWith('/order-help') ? ['built'] : ['original','built']) {
                const img=new Image();
                img.alt=kind+' capture';
                img.dataset.kind=kind;
                const timeout = setTimeout(() => {
                    if (sheet.contains(img) && !img.complete) img.removeAttribute('src');
                    else return;
                    img.dataset.failed = '1';
                    show();
                }, 12000);
                ctrl.signal.addEventListener('abort', () => {
                    clearTimeout(timeout);
                    img.removeAttribute('src');
                }, {once:true});
                img.onload = img.onerror = event => {
                    clearTimeout(timeout);
                    if (request !== ctrl || !root.isConnected) return;
                    if (event.type === 'error') img.dataset.failed = '1';
                    show();
                };
                img.src=url+'/scene-evidence/'+kind+params+'&digest='+data.digest;
                sheet.append(img);
            }
            show();
        } catch {
            if (request===ctrl) status.textContent='Acceptance blocked · matching design unavailable';
        } finally { clearTimeout(timer); }
    }
    for (const btn of controls.querySelectorAll('[data-width]')) btn.onclick=()=>{artboard.width=btn.dataset.width;load();};
    for (const btn of root.querySelectorAll('[data-view]')) btn.onclick=()=>{mode=btn.dataset.view;show();};
    state.onchange=load;
    size.onclick=()=>{full=!full;fit();};
    const observer=new ResizeObserver(fit);
    observer.observe(sheet.parentElement);
    const cleanup=new MutationObserver(()=>{
        if (!root.isConnected) {request?.abort();observer.disconnect();cleanup.disconnect();}
    });
    cleanup.observe(document.body,{childList:true,subtree:true});
    load();
}
