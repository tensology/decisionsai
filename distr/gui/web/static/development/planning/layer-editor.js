import { esc, openDrawer } from './canvas-chrome.js?v=20261103-ifaces3';

export const LAYER_TYPES = [
    { kind: 'text', label: 'Text overlay' },
    { kind: 'image', label: 'Image / SVG' },
    { kind: 'widget', label: 'Widget (HTML / CSS)' },
    { kind: 'hyperframe', label: 'HyperFrame card' },
    { kind: 'audio', label: 'Audio track (Voice / Music / SFX)' },
    { kind: 'captions', label: 'Captions (.vtt)' },
];

const WIDGET_PRESETS = {
    lower_third: {
        label: 'Lower third',
        html: '<div style="padding:10px 16px;border-radius:10px;background:rgba(15,23,42,.88);border:1px solid rgba(251,146,60,.55);color:#f8fafc;backdrop-filter:blur(8px);transform:translateY(calc((1 - min(1, var(--tl-progress, 0) * 4)) * 12px));opacity:min(1, var(--tl-progress, 1) * 5)"><div style="font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:#fb923c;font-weight:700">Step highlight</div><div style="font-size:16px;font-weight:700;margin-top:2px">DecisionsAI Planning Workflow</div></div>',
        x: 24, y: 80, width_pct: 42,
    },
    callout_pill: {
        label: 'Callout pill',
        html: '<div style="display:inline-flex;align-items:center;gap:8px;padding:7px 14px;border-radius:999px;background:rgba(249,115,22,.92);color:#fff;font-size:13px;font-weight:700;box-shadow:0 8px 24px rgba(0,0,0,.35)"><span>&#9679;</span><span>Click here to review boards</span></div>',
        x: 50, y: 20, width_pct: 36,
    },
    progress_bar: {
        label: 'Progress bar',
        html: '<div style="width:100%;padding:8px 12px;border-radius:8px;background:rgba(15,23,42,.8);border:1px solid rgba(148,163,184,.25);color:#e2e8f0;font-size:12px"><div style="display:flex;justify-content:space-between;margin-bottom:5px;font-weight:600"><span>Chapter progress</span><span>Live</span></div><div style="height:6px;border-radius:999px;background:rgba(255,255,255,.12);overflow:hidden"><div style="height:100%;width:calc(var(--tl-progress, .5) * 100%);background:linear-gradient(90deg,#f97316,#fbbf24);border-radius:999px"></div></div></div>',
        x: 50, y: 88, width_pct: 46,
    },
};

export function sanitizeSvgOrHtml(raw) {
    const source = String(raw || '').trim();
    if (!source) return '';
    const parser = new DOMParser();
    const doc = parser.parseFromString(source, 'text/html');
    const blocked = doc.querySelectorAll('script, iframe, object, embed, link[rel="import"], meta, base, form, frame, frameset');
    blocked.forEach((node) => node.remove());
    const walk = doc.body.querySelectorAll('*');
    for (const el of walk) {
        for (const attr of [...el.attributes]) {
            const name = attr.name.toLowerCase();
            const val = String(attr.value || '').trim().toLowerCase();
            if (name.startsWith('on') || name === 'srcdoc') {
                el.removeAttribute(attr.name);
            } else if ((name === 'href' || name === 'src' || name === 'xlink:href') && (val.startsWith('javascript:') || val.startsWith('data:text/html'))) {
                el.removeAttribute(attr.name);
            }
        }
    }
    return doc.body.innerHTML;
}

export function openLayerMenu(anchorOrPoint, { onPick, returnFocus = null } = {}) {
    document.querySelector('.shot-tl-add-layer-menu')?.remove();
    const menu = document.createElement('div');
    menu.className = 'board-context-menu shot-tl-context-menu shot-tl-add-layer-menu';
    menu.setAttribute('role', 'menu');
    menu.setAttribute('aria-label', 'Add timeline layer');
    const ac = new AbortController();
    const close = ({ restore = false } = {}) => {
        ac.abort();
        menu.remove();
        if (restore && returnFocus?.isConnected) returnFocus.focus({ preventScroll: true });
    };
    menu.replaceChildren(...LAYER_TYPES.map((item) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.setAttribute('role', 'menuitem');
        btn.textContent = item.label;
        btn.addEventListener('click', (e) => {
            e.stopPropagation();
            close();
            onPick?.(item.kind);
        });
        return btn;
    }));
    document.body.append(menu);
    let clientX = 16;
    let clientY = 16;
    if (anchorOrPoint instanceof HTMLElement) {
        const r = anchorOrPoint.getBoundingClientRect();
        clientX = r.left;
        clientY = r.top - menu.offsetHeight - 6;
        if (clientY < 8) clientY = r.bottom + 6;
    } else if (anchorOrPoint && Number.isFinite(anchorOrPoint.clientX)) {
        clientX = anchorOrPoint.clientX;
        clientY = anchorOrPoint.clientY;
    }
    const rect = menu.getBoundingClientRect();
    menu.style.position = 'fixed';
    menu.style.left = `${Math.round(Math.max(8, Math.min(clientX, window.innerWidth - rect.width - 8)))}px`;
    menu.style.top = `${Math.round(Math.max(8, Math.min(clientY, window.innerHeight - rect.height - 8)))}px`;

    menu.addEventListener('keydown', (e) => {
        const items = [...menu.querySelectorAll('button:not(:disabled)')];
        if (!items.length) return;
        const idx = items.indexOf(document.activeElement);
        if (e.key === 'Escape') { e.preventDefault(); close({ restore: true }); }
        else if (e.key === 'ArrowDown') { e.preventDefault(); items[(idx + 1) % items.length].focus(); }
        else if (e.key === 'ArrowUp') { e.preventDefault(); items[(idx - 1 + items.length) % items.length].focus(); }
    }, { signal: ac.signal });
    document.addEventListener('pointerdown', (e) => {
        if (!menu.contains(e.target)) close();
    }, { signal: ac.signal });
    menu.querySelector('button')?.focus({ preventScroll: true });
}

export function openLayerEditor({
    opener = document.activeElement,
    layer = {},
    totalDuration = 10,
    playheadTime = 0,
    projectMedia = { items: [], hyperframes: [] },
    onSave = null,
    onDelete = null,
    onUploadMedia = null,
    onCreateHyperframe = null,
} = {}) {
    const isNew = !layer?.id;
    const kind = layer?.kind || 'text';
    const typeMeta = LAYER_TYPES.find((t) => t.kind === kind) || LAYER_TYPES[0];
    const items = Array.isArray(projectMedia?.items) ? projectMedia.items : [];
    const hyperframes = Array.isArray(projectMedia?.hyperframes) ? projectMedia.hyperframes : [];
    const images = items.filter((m) => m.kind === 'image');
    const audios = items.filter((m) => m.kind === 'audio');
    const captions = items.filter((m) => m.kind === 'captions' || String(m.name || '').toLowerCase().endsWith('.vtt'));

    const startVal = Number.isFinite(Number(layer.start)) ? Number(layer.start) : Math.max(0, Math.round(playheadTime * 100) / 100);
    const durDefault = kind === 'captions' || kind === 'audio' ? Math.max(2, totalDuration) : 4;
    const durVal = Number.isFinite(Number(layer.duration)) && Number(layer.duration) > 0 ? Number(layer.duration) : durDefault;
    const isVisual = ['text', 'image', 'widget', 'hyperframe'].includes(kind);

    const mediaOptions = (list, selectedPath, emptyLabel) => {
        const opts = [`<option value="">${esc(emptyLabel)}</option>`];
        for (const item of list) {
            const val = item.rel_path || item.url || '';
            const sel = val === selectedPath || item.url === selectedPath ? ' selected' : '';
            opts.push(`<option value="${esc(val)}"${sel}>${esc(item.rel_path || item.name)}</option>`);
        }
        if (selectedPath && !list.some((item) => item.rel_path === selectedPath || item.url === selectedPath)) {
            opts.push(`<option value="${esc(selectedPath)}" selected>${esc(selectedPath)}</option>`);
        }
        return opts.join('');
    };

    const html = `
        <form class="plan-layer-form" data-layer-form>
            <div class="plan-layer-body">
                <div class="plan-layer-row-head">
                    <span class="plan-board-kind-badge">${esc(typeMeta.label)}</span>
                    ${isNew ? '<span class="plan-layer-hint">Adjust timing below or drag on timeline after saving.</span>' : ''}
                </div>
                <div class="plan-layer-grid-2">
                    <label>Name
                        <input type="text" name="name" value="${esc(layer.name || typeMeta.label)}" required maxlength="80">
                    </label>
                    <label>Lane / Track
                        <input type="text" name="lane" value="${esc(layer.lane || (kind === 'audio' ? (layer.stem || 'Audio') : typeMeta.label.split(' ')[0]))}" maxlength="40">
                    </label>
                </div>
                <div class="plan-layer-grid-3">
                    <label>Start (s)
                        <input type="number" name="start" step="0.05" min="0" value="${startVal.toFixed(2)}">
                    </label>
                    <label>Duration (s)
                        <input type="number" name="duration" step="0.05" min="0.2" value="${durVal.toFixed(2)}">
                    </label>
                    ${isVisual ? `<label>Animation
                        <select name="animation">
                            ${[['none', 'None'], ['fade', 'Fade in / out'], ['slide-up', 'Slide up'], ['pop', 'Pop']].map(([v, l]) => `<option value="${v}"${(layer.animation || 'fade') === v ? ' selected' : ''}>${l}</option>`).join('')}
                        </select>
                    </label>` : `<label>Stem / Role
                        <select name="stem">
                            ${[['voice', 'Voiceover'], ['music', 'Music bed'], ['sfx', 'SFX'], ['captions', 'Captions']].map(([v, l]) => `<option value="${v}"${(layer.stem || kind) === v ? ' selected' : ''}>${l}</option>`).join('')}
                        </select>
                    </label>`}
                </div>
                ${kind === 'text' ? `
                    <label>Text
                        <textarea name="text" rows="3" placeholder="On-screen caption or title text">${esc(layer.text || '')}</textarea>
                    </label>
                    <div class="plan-layer-grid-3">
                        <label>Font size (px)
                            <input type="number" name="font_size" min="12" max="96" value="${Number(layer.font_size) || 28}">
                        </label>
                        <label>Text color
                            <input type="color" name="color" value="${esc(layer.color || '#ffffff')}">
                        </label>
                        <label>Backdrop
                            <select name="bg_style">
                                <option value="pill"${(layer.bg_style || 'pill') === 'pill' ? ' selected' : ''}>Dark pill</option>
                                <option value="card"${layer.bg_style === 'card' ? ' selected' : ''}>Accent card</option>
                                <option value="transparent"${layer.bg_style === 'transparent' ? ' selected' : ''}>Transparent</option>
                            </select>
                        </label>
                    </div>
                ` : ''}
                ${kind === 'image' ? `
                    <label>Project image / SVG (from media/)
                        <div class="plan-layer-inline-pick">
                            <select name="media_path">${mediaOptions(images, layer.media_path || layer.url || '', 'Choose workspace image or SVG...')}</select>
                            <button type="button" class="header-button" data-layer-upload="assets">Upload</button>
                            <input type="file" accept="image/*,.svg" data-layer-upload-input hidden>
                        </div>
                    </label>
                    <label>Or paste inline SVG / vector markup
                        <textarea name="svg" rows="4" placeholder="<svg viewBox='0 0 120 40'>...</svg>">${esc(layer.svg || '')}</textarea>
                    </label>
                ` : ''}
                ${kind === 'widget' ? `
                    <div class="plan-layer-presets">
                        <span>Quick presets:</span>
                        ${Object.entries(WIDGET_PRESETS).map(([k, p]) => `<button type="button" class="header-button plan-previz-chip" data-widget-preset="${esc(k)}">${esc(p.label)}</button>`).join('')}
                    </div>
                    <label>Widget HTML / CSS (sanitized, uses CSS var --tl-progress 0..1)
                        <textarea name="html" rows="6" placeholder="<div>...</div>">${esc(layer.html || WIDGET_PRESETS.lower_third.html)}</textarea>
                    </label>
                ` : ''}
                ${kind === 'hyperframe' ? `
                    <label>HyperFrame composition
                        <select name="composition_slug">
                            <option value="">Choose composition...</option>
                            ${hyperframes.map((hf) => `<option value="${esc(hf.slug)}"${(layer.composition_slug || layer.slug) === hf.slug ? ' selected' : ''}>${esc(hf.name)} (${Number(hf.duration_s || 0).toFixed(1)}s)</option>`).join('')}
                        </select>
                    </label>
                    <label>Composition in-offset (s)
                        <input type="number" name="in_offset" step="0.1" min="0" value="${Number(layer.in_offset) || 0}">
                    </label>
                    <details class="plan-previz-details">
                        <summary>+ Scaffold new HyperFrame composition in media/hyperframes/</summary>
                        <div class="plan-layer-hf-create">
                            <label>Card title <input type="text" data-hf-title placeholder="e.g. Chapter Intro Card"></label>
                            <label>Subtitle <input type="text" data-hf-subtitle placeholder="DecisionsAI Walkthrough"></label>
                            <div class="plan-layer-grid-2">
                                <label>Accent <input type="color" data-hf-accent value="#f97316"></label>
                                <label>Length (s) <input type="number" data-hf-dur step="0.5" min="1" max="60" value="4"></label>
                            </div>
                            <button type="button" class="header-button" data-hf-create-btn>Create &amp; select HyperFrame</button>
                        </div>
                    </details>
                ` : ''}
                ${kind === 'audio' ? `
                    <label>Audio file (from media/audio/)
                        <div class="plan-layer-inline-pick">
                            <select name="media_path">${mediaOptions(audios, layer.media_path || layer.url || '', 'Choose workspace audio track...')}</select>
                            <button type="button" class="header-button" data-layer-upload="audio">Upload WAV/MP3</button>
                            <input type="file" accept="audio/*,.wav,.mp3,.m4a,.ogg" data-layer-upload-input hidden>
                        </div>
                    </label>
                    <div class="plan-layer-grid-3">
                        <label>Source offset (s)
                            <input type="number" name="source_start" step="0.1" min="0" value="${Number(layer.source_start) || 0}">
                        </label>
                        <label>Volume (%)
                            <input type="number" name="volume" min="0" max="200" step="5" value="${Math.round((layer.volume != null ? Number(layer.volume) : 1) * 100)}">
                        </label>
                        <label>Fade in / out (s)
                            <div class="plan-layer-grid-2">
                                <input type="number" name="fade_in" min="0" max="10" step="0.1" value="${Number(layer.fade_in) || 0}" aria-label="Fade in seconds">
                                <input type="number" name="fade_out" min="0" max="10" step="0.1" value="${Number(layer.fade_out) || 0}" aria-label="Fade out seconds">
                            </div>
                        </label>
                    </div>
                    <label class="plan-board-pop-check">
                        <input type="checkbox" name="muted"${layer.muted ? ' checked' : ''}> Mute this audio track
                    </label>
                ` : ''}
                ${kind === 'captions' ? `
                    <label>WebVTT subtitles file (.vtt)
                        <div class="plan-layer-inline-pick">
                            <select name="media_path">${mediaOptions(captions, layer.media_path || layer.url || '', 'Choose workspace .vtt file...')}</select>
                            <button type="button" class="header-button" data-layer-upload="captions">Upload .vtt</button>
                            <input type="file" accept=".vtt,text/vtt" data-layer-upload-input hidden>
                        </div>
                    </label>
                    <label>Placement
                        <select name="position">
                            <option value="bottom"${(layer.position || 'bottom') === 'bottom' ? ' selected' : ''}>Bottom center</option>
                            <option value="top"${layer.position === 'top' ? ' selected' : ''}>Top center</option>
                        </select>
                    </label>
                ` : ''}
                ${isVisual ? `
                    <div class="plan-layer-grid-4">
                        <label>X (%)
                            <input type="number" name="x" min="5" max="95" value="${Math.round(Number(layer.x ?? 50))}">
                        </label>
                        <label>Y (%)
                            <input type="number" name="y" min="5" max="95" value="${Math.round(Number(layer.y ?? (kind === 'text' ? 14 : 50)))}">
                        </label>
                        <label>Width (%)
                            <input type="number" name="width_pct" min="8" max="100" value="${Math.round(Number(layer.width_pct ?? (kind === 'hyperframe' ? 100 : kind === 'text' ? 84 : 38)))}">
                        </label>
                        <label>Opacity
                            <input type="number" name="opacity" min="0.05" max="1" step="0.05" value="${Number(layer.opacity ?? 1).toFixed(2)}">
                        </label>
                    </div>
                ` : ''}
                <p class="plan-final-err" data-layer-error hidden></p>
            </div>
            <footer class="plan-layer-foot">
                ${!isNew && onDelete ? '<button type="button" class="header-button" data-layer-delete>Remove</button>' : ''}
                <span class="plan-layer-spacer"></span>
                <button type="button" class="header-button" data-layer-cancel>Cancel</button>
                <button type="submit" class="header-button primary">${isNew ? 'Add layer' : 'Save layer'}</button>
            </footer>
        </form>
    `;

    const shell = openDrawer({
        title: isNew ? `Add ${typeMeta.label}` : `Edit ${layer.name || typeMeta.label}`,
        opener,
        html,
        className: 'plan-layer-drawer',
    });

    const form = shell.drawer.querySelector('[data-layer-form]');
    const errEl = form.querySelector('[data-layer-error]');
    const showErr = (msg) => {
        if (!errEl) return;
        errEl.textContent = msg || '';
        errEl.hidden = !msg;
    };

    form.querySelector('[data-layer-cancel]')?.addEventListener('click', shell.close);
    form.querySelector('[data-layer-delete]')?.addEventListener('click', async () => {
        await onDelete?.(layer);
        shell.close();
    });

    form.querySelectorAll('[data-widget-preset]').forEach((btn) => {
        btn.addEventListener('click', () => {
            const preset = WIDGET_PRESETS[btn.dataset.widgetPreset];
            if (!preset) return;
            form.elements.html.value = preset.html;
            if (form.elements.x) form.elements.x.value = preset.x;
            if (form.elements.y) form.elements.y.value = preset.y;
            if (form.elements.width_pct) form.elements.width_pct.value = preset.width_pct;
            if (!form.elements.name.value || form.elements.name.value === typeMeta.label) form.elements.name.value = preset.label;
        });
    });

    const uploadBtn = form.querySelector('[data-layer-upload]');
    const uploadInput = form.querySelector('[data-layer-upload-input]');
    if (uploadBtn && uploadInput) {
        uploadBtn.addEventListener('click', () => uploadInput.click());
        uploadInput.addEventListener('change', async () => {
            const file = uploadInput.files?.[0];
            uploadInput.value = '';
            if (!file || !onUploadMedia) return;
            uploadBtn.disabled = true;
            try {
                const uploaded = await onUploadMedia(file, uploadBtn.dataset.layerUpload || 'assets');
                if (uploaded?.rel_path) {
                    const sel = form.elements.media_path;
                    if (sel) {
                        const opt = document.createElement('option');
                        opt.value = uploaded.rel_path;
                        opt.textContent = uploaded.rel_path;
                        sel.append(opt);
                        sel.value = uploaded.rel_path;
                    }
                    if (form.elements.name && (!form.elements.name.value || form.elements.name.value === typeMeta.label)) {
                        form.elements.name.value = uploaded.name || file.name;
                    }
                }
            } catch (err) {
                showErr(err?.message || 'Upload failed.');
            } finally {
                uploadBtn.disabled = false;
            }
        });
    }

    const hfCreateBtn = form.querySelector('[data-hf-create-btn]');
    hfCreateBtn?.addEventListener('click', async () => {
        if (!onCreateHyperframe) return;
        const title = form.querySelector('[data-hf-title]')?.value?.trim() || form.elements.name?.value?.trim() || 'Chapter Card';
        const subtitle = form.querySelector('[data-hf-subtitle]')?.value?.trim() || '';
        const accent_color = form.querySelector('[data-hf-accent]')?.value || '#f97316';
        const duration_s = Number(form.querySelector('[data-hf-dur]')?.value) || 4;
        hfCreateBtn.disabled = true;
        showErr('');
        try {
            const created = await onCreateHyperframe({ title, subtitle, accent_color, duration_s });
            if (created?.slug && form.elements.composition_slug) {
                const opt = document.createElement('option');
                opt.value = created.slug;
                opt.textContent = `${created.name} (${Number(created.duration_s || duration_s).toFixed(1)}s)`;
                form.elements.composition_slug.append(opt);
                form.elements.composition_slug.value = created.slug;
                if (form.elements.duration) form.elements.duration.value = Number(created.duration_s || duration_s).toFixed(2);
                if (form.elements.name) form.elements.name.value = created.name || title;
            }
        } catch (err) {
            showErr(err?.message || 'Could not create HyperFrame composition.');
        } finally {
            hfCreateBtn.disabled = false;
        }
    });

    form.addEventListener('submit', async (e) => {
        e.preventDefault();
        showErr('');
        const next = {
            ...layer,
            id: layer.id || `${kind}-${Date.now().toString(36)}`,
            kind,
            name: form.elements.name.value.trim() || typeMeta.label,
            lane: form.elements.lane.value.trim() || typeMeta.label.split(' ')[0],
            start: Math.max(0, Math.round((Number(form.elements.start.value) || 0) * 100) / 100),
            duration: Math.max(0.2, Math.round((Number(form.elements.duration.value) || 2) * 100) / 100),
        };
        if (isVisual) {
            next.x = Math.max(0, Math.min(100, Number(form.elements.x.value) || 50));
            next.y = Math.max(0, Math.min(100, Number(form.elements.y.value) || 50));
            next.width_pct = Math.max(5, Math.min(100, Number(form.elements.width_pct.value) || 40));
            next.opacity = Math.max(0.05, Math.min(1, Number(form.elements.opacity.value) || 1));
            next.animation = form.elements.animation?.value || 'fade';
        }
        if (kind === 'text') {
            next.text = form.elements.text.value;
            if (!next.text.trim()) { showErr('Enter text for this overlay.'); return; }
            next.font_size = Math.max(12, Math.min(96, Number(form.elements.font_size.value) || 28));
            next.color = form.elements.color.value || '#ffffff';
            next.bg_style = form.elements.bg_style.value || 'pill';
        } else if (kind === 'image') {
            next.media_path = form.elements.media_path.value.trim();
            next.svg = sanitizeSvgOrHtml(form.elements.svg.value);
            if (!next.media_path && !next.svg) { showErr('Select an image file or provide SVG markup.'); return; }
        } else if (kind === 'widget') {
            next.html = sanitizeSvgOrHtml(form.elements.html.value);
            if (!next.html) { showErr('Provide widget HTML markup.'); return; }
        } else if (kind === 'hyperframe') {
            next.composition_slug = form.elements.composition_slug.value.trim();
            next.in_offset = Math.max(0, Number(form.elements.in_offset.value) || 0);
            if (!next.composition_slug) { showErr('Select or create a HyperFrame composition.'); return; }
        } else if (kind === 'audio') {
            next.media_path = form.elements.media_path.value.trim();
            if (!next.media_path && !next.url && !next.asset_id && !next.screen_key) {
                showErr('Choose or upload an audio file.');
                return;
            }
            next.stem = form.elements.stem?.value || 'music';
            next.source_start = Math.max(0, Number(form.elements.source_start.value) || 0);
            next.volume = Math.max(0, Math.min(2, (Number(form.elements.volume.value) || 100) / 100));
            next.fade_in = Math.max(0, Number(form.elements.fade_in.value) || 0);
            next.fade_out = Math.max(0, Number(form.elements.fade_out.value) || 0);
            next.muted = Boolean(form.elements.muted.checked);
        } else if (kind === 'captions') {
            next.media_path = form.elements.media_path.value.trim();
            if (!next.media_path && !next.url) { showErr('Select or upload a .vtt caption file.'); return; }
            next.position = form.elements.position?.value || 'bottom';
        }
        await onSave?.(next);
        shell.close();
    });

    return shell;
}
