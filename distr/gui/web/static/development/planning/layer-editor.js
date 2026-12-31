import { esc, openDrawer } from './canvas-chrome.js?v=20261103-ifaces3';
import { CUTROOM_ICONS, EXIT_TRANSITION_OPTIONS, TRANSITION_OPTIONS } from './cutroom-icons.js?v=20261215-elements1';

export const LAYER_TYPES = [
    { kind: 'text', label: 'Text overlay' },
    { kind: 'card', label: 'Icon card' },
    { kind: 'image', label: 'Image / SVG' },
    { kind: 'widget', label: 'Widget (HTML / CSS)' },
    { kind: 'hyperframe', label: 'HyperFrame card' },
    { kind: 'blender_3d', label: '3D Scene (Blender)' },
    { kind: 'audio', label: 'Audio track (Voice / Music / SFX)' },
    { kind: 'captions', label: 'Captions (.vtt)' },
];

// Flatten a .pen scene frame into real hierarchy rows for the page editor layers panel.
export function sceneLayerRows(rootFrame) {
    if (!rootFrame || typeof rootFrame !== 'object') return [];
    const rows = [];
    const visit = (node, depth, parentId) => {
        if (!node || typeof node !== 'object') return;
        const id = String(node.id || node.name || `node-${rows.length}`);
        const children = Array.isArray(node.children) ? node.children : [];
        rows.push({
            id,
            name: String(node.name || node.characters || node.type || id),
            type: String(node.type || 'FRAME'),
            depth,
            parentId,
            hasChildren: children.length > 0,
            container: children.length > 0 || ['FRAME', 'GROUP', 'COMPONENT', 'INSTANCE'].includes(String(node.type || '')),
        });
        for (const child of children) visit(child, depth + 1, id);
    };
    visit(rootFrame, 0, null);
    return rows;
}

export function nextSceneLayerId(rows, currentId, delta) {
    if (!Array.isArray(rows) || !rows.length) return null;
    const index = rows.findIndex(row => row.id === currentId);
    const next = rows[Math.max(0, Math.min(rows.length - 1, (index < 0 ? 0 : index) + delta))];
    return next ? next.id : null;
}

const CARD_SWATCHES = ['#f97316', '#38bdf8', '#4ade80', '#f87171', '#c084fc', '#fbbf24'];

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

export function openLayerMenu(anchorOrPoint, { onPick, extraActions = [], returnFocus = null } = {}) {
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
    const nodes = LAYER_TYPES.map((item) => {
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
    });
    if (Array.isArray(extraActions) && extraActions.length) {
        const sep = document.createElement('div');
        sep.className = 'plan-actions-divider';
        sep.setAttribute('role', 'separator');
        nodes.push(sep);
        for (const act of extraActions) {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.setAttribute('role', 'menuitem');
            btn.textContent = act.label;
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                close();
                act.action?.();
            });
            nodes.push(btn);
        }
    }
    menu.replaceChildren(...nodes);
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
    onRenderBlender3d = null,
} = {}) {
    const isNew = !layer?.id;
    const kind = layer?.kind || 'text';
    const typeMeta = LAYER_TYPES.find((t) => t.kind === kind) || LAYER_TYPES[0];
    const items = Array.isArray(projectMedia?.items) ? projectMedia.items : [];
    const hyperframes = Array.isArray(projectMedia?.hyperframes) ? projectMedia.hyperframes : [];
    const blendFiles = Array.isArray(projectMedia?.blend_files) ? projectMedia.blend_files : [];
    const images = items.filter((m) => m.kind === 'image');
    const audios = items.filter((m) => m.kind === 'audio');
    const captions = items.filter((m) => m.kind === 'captions' || String(m.name || '').toLowerCase().endsWith('.vtt'));

    const startVal = Number.isFinite(Number(layer.start)) ? Number(layer.start) : Math.max(0, Math.round(playheadTime * 100) / 100);
    const durDefault = kind === 'captions' || kind === 'audio' ? Math.max(2, totalDuration) : 4;
    const durVal = Number.isFinite(Number(layer.duration)) && Number(layer.duration) > 0 ? Number(layer.duration) : durDefault;
    const isVisual = ['text', 'card', 'image', 'widget', 'hyperframe', 'blender_3d'].includes(kind);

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
                    ${isVisual ? `<label>Entrance animation
                        <select name="animation">
                            ${TRANSITION_OPTIONS.map(([v, l]) => `<option value="${v}"${(layer.animation || 'fade') === v ? ' selected' : ''}>${l}</option>`).join('')}
                        </select>
                    </label>` : `<label>Stem / Role
                        <select name="stem">
                            ${[['voice', 'Voiceover'], ['music', 'Music bed'], ['sfx', 'SFX'], ['captions', 'Captions']].map(([v, l]) => `<option value="${v}"${(layer.stem || kind) === v ? ' selected' : ''}>${l}</option>`).join('')}
                        </select>
                    </label>`}
                </div>
                ${isVisual ? `
                    <div class="plan-layer-grid-3">
                        <label>Exit animation
                            <select name="exit_animation">
                                ${EXIT_TRANSITION_OPTIONS.map(([v, l]) => `<option value="${v}"${(layer.exit_animation || 'auto') === v ? ' selected' : ''}>${l}</option>`).join('')}
                            </select>
                        </label>
                        <label>Enter dur (s)
                            <input type="number" name="anim_in_s" step="0.05" min="0.05" max="3" value="${Number(layer.anim_in_s ?? 0.45).toFixed(2)}">
                        </label>
                        <label>Rotation (deg)
                            <input type="number" name="rotation" step="0.5" min="-25" max="25" value="${Number(layer.rotation || 0)}">
                        </label>
                    </div>
                ` : ''}
                ${kind === 'card' ? `
                    <div class="plan-layer-grid-2">
                        <label>Card title
                            <input type="text" name="title" value="${esc(layer.title || layer.name || 'Key Feature')}" required maxlength="120" placeholder="e.g. Scattered Terminals">
                        </label>
                        <label>Pill / Badge (optional)
                            <input type="text" name="subtitle" value="${esc(layer.subtitle || '')}" maxlength="80" placeholder="e.g. Local or Cloud">
                        </label>
                    </div>
                    <div class="plan-layer-grid-2">
                        <label>Card style
                            <select name="card_style">
                                ${[['tile', 'Tile card'], ['emblem', 'Glowing emblem card'], ['row', 'Horizontal banner / row']].map(([v, l]) => `<option value="${v}"${(layer.card_style || 'tile') === v ? ' selected' : ''}>${l}</option>`).join('')}
                            </select>
                        </label>
                        <label>Accent color
                            <div class="plan-color-swatches">
                                <input type="color" name="accent_color" value="${esc(layer.accent_color || '#f97316')}">
                                ${CARD_SWATCHES.map((hex) => `<button type="button" class="plan-color-swatch" data-card-swatch="${hex}" style="background:${hex}" title="Use ${hex}" aria-label="Use ${hex}"></button>`).join('')}
                            </div>
                        </label>
                    </div>
                    <div class="plan-layer-icon-field">
                        <span class="plan-layer-hint">Icon (${esc(layer.icon || 'spark')})</span>
                        <input type="hidden" name="icon" value="${esc(layer.icon || 'spark')}">
                        <div class="plan-icon-grid" role="radiogroup" aria-label="Card icon">
                            ${Object.entries(CUTROOM_ICONS).map(([key, pathMarkup]) => {
                                const active = (layer.icon || 'spark') === key;
                                const svg = pathMarkup
                                    ? `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${pathMarkup}</svg>`
                                    : '<span>&#8709;</span>';
                                return `<button type="button" class="plan-icon-btn${active ? ' is-selected' : ''}" data-card-icon="${esc(key)}" title="${esc(key)}" aria-pressed="${active}">${svg}</button>`;
                            }).join('')}
                        </div>
                    </div>
                ` : ''}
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
                                <option value="transparent"${layer.bg_style === 'transparent' ? ' selected' : ''}>Transparent</option>
                                <option value="pill"${(layer.bg_style || 'pill') === 'pill' ? ' selected' : ''}>Dark pill</option>
                                <option value="white-pill"${layer.bg_style === 'white-pill' ? ' selected' : ''}>White pill</option>
                                <option value="card"${layer.bg_style === 'card' ? ' selected' : ''}>Accent card</option>
                                <option value="bar"${layer.bg_style === 'bar' ? ' selected' : ''}>Orange divider bar</option>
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
                        <summary>+ Scaffold new HyperFrame / 3D CSS composition in media/hyperframes/</summary>
                        <div class="plan-layer-hf-create">
                            <label>Template style
                                <select data-hf-template>
                                    <option value="">Standard intro card</option>
                                    <option value="3d-device-frame">3D Device Frame (perspective screen)</option>
                                    <option value="3d-camera-tilt">3D Camera Tilt</option>
                                    <option value="3d-floating-hero">3D Floating Hero Badge</option>
                                </select>
                            </label>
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
                ${kind === 'blender_3d' ? `
                    <label>Content type
                        <select name="content_type">
                            ${[['hybrid', 'Hybrid'], ['presentation', 'Presentation / 2D'], ['intro_3d', '3D intro']].map(([v, l]) => `<option value="${v}"${(layer.content_type || 'hybrid') === v ? ' selected' : ''}>${l}</option>`).join('')}
                        </select>
                    </label>
                    <div class="plan-layer-grid-2">
                        <label>3D Entity / Scene
                            <select name="entity_kind">
                                ${[['device', '3D Device Frame'], ['mascot', '3D Mascot / Companion'], ['glass_orb', 'Glowing 3D Orb'], ['text_3d', 'Extruded 3D Title'], ['stage', 'Studio Proxy Stage'], ['custom_blend', 'Custom .blend File']].map(([v, l]) => `<option value="${v}"${(layer.entity_kind || 'device') === v ? ' selected' : ''}>${l}</option>`).join('')}
                            </select>
                        </label>
                        <label>Camera Move
                            <select name="camera_move">
                                ${[['orbit_right', 'Orbit Right'], ['orbit_left', 'Orbit Left'], ['push_in', 'Hero Push In'], ['pull_out', 'Dolly Pull Out'], ['pan_left', 'Pan Left'], ['pan_right', 'Pan Right'], ['static', 'Static Locked']].map(([v, l]) => `<option value="${v}"${(layer.camera_move || 'orbit_right') === v ? ' selected' : ''}>${l}</option>`).join('')}
                            </select>
                        </label>
                    </div>
                    <div class="plan-layer-grid-3">
                        <label>Lighting
                            <select name="lighting">
                                ${[['studio', 'Studio'], ['rim', 'Cyan/Orange Rim'], ['dramatic', 'Dramatic'], ['soft', 'Soft Fill']].map(([v, l]) => `<option value="${v}"${(layer.lighting || 'studio') === v ? ' selected' : ''}>${l}</option>`).join('')}
                            </select>
                        </label>
                        <label>Accent <input type="color" name="accent_color" value="${esc(layer.accent_color || '#f97316')}"></label>
                        <label>In-offset (s) <input type="number" name="in_offset" step="0.1" min="0" value="${Number(layer.in_offset) || 0}"></label>
                    </div>
                    <label>3D Title / Text (used for Extruded 3D Title or label)
                        <input type="text" name="text_3d" value="${esc(layer.text_3d || layer.title || '')}" placeholder="DecisionsAI" maxlength="80">
                    </label>
                    <label>Optional .blend file (for custom_blend or project asset)
                        <select name="blend_path">
                            <option value="">Built-in AI procedural rig</option>
                            ${blendFiles.map((bf) => {
                                const p = bf.rel_path || bf;
                                return `<option value="${esc(p)}"${layer.blend_path === p ? ' selected' : ''}>${esc(p)}</option>`;
                            }).join('')}
                            ${layer.blend_path && !blendFiles.some((bf) => (bf.rel_path || bf) === layer.blend_path) ? `<option value="${esc(layer.blend_path)}" selected>${esc(layer.blend_path)}</option>` : ''}
                        </select>
                    </label>
                    <label class="plan-layer-check">
                        <input type="checkbox" name="transparent"${layer.transparent !== false ? ' checked' : ''}>
                        Transparent alpha overlay (VP9 .webm preview + RGBA .mov 1:1 MP4 export)
                    </label>
                    <input type="hidden" name="webm_path" value="${esc(layer.media_path || layer.webm_path || '')}">
                    <input type="hidden" name="mov_path" value="${esc(layer.export_media_path || layer.mov_path || '')}">
                    <input type="hidden" name="poster_path" value="${esc(layer.poster_path || '')}">
                    <div class="plan-layer-row-head">
                        <button type="button" class="header-button" data-b3d-render-btn>Render 3D Alpha Overlay</button>
                        <span class="plan-layer-hint" data-b3d-status>${(layer.media_path || layer.webm_path) ? `Rendered: ${esc(layer.media_path || layer.webm_path)}` : 'Not rendered yet - renders locally via Blender.'}</span>
                    </div>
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
                            <input type="number" name="x" min="0" max="100" step="0.5" value="${Number.isFinite(Number(layer.x)) ? Number(layer.x) : 50}">
                        </label>
                        <label>Y (%)
                            <input type="number" name="y" min="0" max="100" step="0.5" value="${Number.isFinite(Number(layer.y)) ? Number(layer.y) : (kind === 'text' ? 14 : 50)}">
                        </label>
                        <label>Width (%)
                            <input type="number" name="width_pct" min="5" max="100" value="${Math.round(Number(layer.width_pct ?? layer.w ?? (kind === 'hyperframe' ? 100 : kind === 'text' ? 84 : kind === 'card' ? 24 : 38)))}">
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

    form.querySelectorAll('[data-card-icon]').forEach((btn) => {
        btn.addEventListener('click', () => {
            const key = btn.dataset.cardIcon || 'spark';
            if (form.elements.icon) form.elements.icon.value = key;
            form.querySelectorAll('[data-card-icon]').forEach((b) => {
                const on = b === btn;
                b.classList.toggle('is-selected', on);
                b.setAttribute('aria-pressed', String(on));
            });
            const lbl = form.querySelector('.plan-layer-icon-field .plan-layer-hint');
            if (lbl) lbl.textContent = `Icon (${key})`;
        });
    });

    form.querySelectorAll('[data-card-swatch]').forEach((btn) => {
        btn.addEventListener('click', () => {
            if (form.elements.accent_color) form.elements.accent_color.value = btn.dataset.cardSwatch || '#f97316';
        });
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
        const template = form.querySelector('[data-hf-template]')?.value || '';
        const title = form.querySelector('[data-hf-title]')?.value?.trim() || form.elements.name?.value?.trim() || 'Chapter Card';
        const subtitle = form.querySelector('[data-hf-subtitle]')?.value?.trim() || '';
        const accent_color = form.querySelector('[data-hf-accent]')?.value || '#f97316';
        const duration_s = Number(form.querySelector('[data-hf-dur]')?.value) || 4;
        hfCreateBtn.disabled = true;
        showErr('');
        try {
            const created = await onCreateHyperframe({ title, subtitle, accent_color, duration_s, template });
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

    const b3dRenderBtn = form.querySelector('[data-b3d-render-btn]');
    const b3dStatus = form.querySelector('[data-b3d-status]');
    b3dRenderBtn?.addEventListener('click', async () => {
        if (!onRenderBlender3d) return;
        b3dRenderBtn.disabled = true;
        showErr('');
        if (b3dStatus) b3dStatus.textContent = 'Rendering 3D overlay in Blender (VP9 alpha + RGBA MOV)...';
        try {
            const spec = {
                id: layer.id || `blender_3d-${Date.now().toString(36)}`,
                name: form.elements.name?.value?.trim() || '3D Scene',
                entity_kind: form.elements.entity_kind?.value || 'device',
                camera_move: form.elements.camera_move?.value || 'orbit',
                lighting: form.elements.lighting?.value || 'studio',
                accent_color: form.elements.accent_color?.value || '#f97316',
                text_3d: form.elements.text_3d?.value?.trim() || '',
                blend_path: form.elements.blend_path?.value?.trim() || '',
                transparent: form.elements.transparent ? Boolean(form.elements.transparent.checked) : true,
                duration: Math.max(0.5, Number(form.elements.duration?.value) || 4),
            };
            const res = await onRenderBlender3d(spec);
            const webmRel = res?.media_path || res?.webm_path || '';
            const movRel = res?.export_media_path || res?.mov_path || '';
            if (webmRel && form.elements.webm_path) form.elements.webm_path.value = webmRel;
            if (movRel && form.elements.mov_path) form.elements.mov_path.value = movRel;
            if (res?.poster_path && form.elements.poster_path) form.elements.poster_path.value = res.poster_path;
            if (b3dStatus) b3dStatus.textContent = `Rendered${res?.cached ? ' (cached)' : ''}: ${webmRel || 'ready'}`;
        } catch (err) {
            showErr(err?.message || 'Could not render Blender 3D overlay.');
            if (b3dStatus) b3dStatus.textContent = 'Render failed.';
        } finally {
            b3dRenderBtn.disabled = false;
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
            const rawX = Number(form.elements.x.value);
            const rawY = Number(form.elements.y.value);
            const rawW = Number(form.elements.width_pct.value);
            const rawOp = Number(form.elements.opacity.value);
            const rawRot = Number(form.elements.rotation?.value);
            const boxAnchor = layer.width_pct == null && (layer.w != null || layer.h != null);
            next.x = Math.max(0, Math.min(100, Number.isFinite(rawX) ? rawX : 50));
            next.y = Math.max(0, Math.min(100, Number.isFinite(rawY) ? rawY : 50));
            if (boxAnchor) {
                next.w = Math.max(3, Math.min(100, Number.isFinite(rawW) ? rawW : (Number(layer.w) || 92)));
                delete next.width_pct;
            } else {
                next.width_pct = Math.max(3, Math.min(100, Number.isFinite(rawW) ? rawW : 40));
            }
            next.opacity = Math.max(0.05, Math.min(1, Number.isFinite(rawOp) ? rawOp : 1));
            next.animation = form.elements.animation?.value || 'fade';
            next.exit_animation = form.elements.exit_animation?.value || 'auto';
            next.anim_in_s = Math.max(0.05, Math.min(3, Number(form.elements.anim_in_s?.value) || 0.45));
            next.rotation = Math.max(-25, Math.min(25, Number.isFinite(rawRot) ? rawRot : 0));
        }
        if (kind === 'text') {
            next.text = form.elements.text.value;
            if (!next.text.trim() && form.elements.bg_style.value !== 'bar') { showErr('Enter text for this overlay.'); return; }
            next.font_size = Math.max(12, Math.min(96, Number(form.elements.font_size.value) || 28));
            next.color = form.elements.color.value || '#ffffff';
            next.bg_style = form.elements.bg_style.value || 'pill';
        } else if (kind === 'card') {
            next.title = form.elements.title.value.trim();
            if (!next.title) { showErr('Enter a card title.'); return; }
            next.subtitle = form.elements.subtitle?.value.trim() || '';
            next.card_style = form.elements.card_style?.value || 'tile';
            next.accent_color = form.elements.accent_color?.value || '#f97316';
            next.icon = form.elements.icon?.value || 'spark';
            if (!layer.name || next.name === typeMeta.label) next.name = next.title;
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
            const hfMeta = hyperframes.find((h) => h.slug === next.composition_slug);
            next.canvas_width = Number(next.canvas_width) || Number(hfMeta?.width) || Number(hfMeta?.canvas_width) || 1280;
            next.canvas_height = Number(next.canvas_height) || Number(hfMeta?.height) || Number(hfMeta?.canvas_height) || 800;
        } else if (kind === 'blender_3d') {
            next.content_type = form.elements.content_type?.value || 'hybrid';
            next.entity_kind = form.elements.entity_kind?.value || 'device';
            next.camera_move = form.elements.camera_move?.value || 'orbit';
            next.lighting = form.elements.lighting?.value || 'studio';
            next.accent_color = form.elements.accent_color?.value || '#f97316';
            next.text_3d = form.elements.text_3d?.value?.trim() || '';
            next.blend_path = form.elements.blend_path?.value?.trim() || '';
            next.transparent = form.elements.transparent ? Boolean(form.elements.transparent.checked) : true;
            next.in_offset = Math.max(0, Number(form.elements.in_offset?.value) || 0);
            next.webm_path = form.elements.webm_path?.value?.trim() || next.webm_path || '';
            next.mov_path = form.elements.mov_path?.value?.trim() || next.mov_path || '';
            next.poster_path = form.elements.poster_path?.value?.trim() || next.poster_path || '';
            if (next.webm_path) next.media_path = next.webm_path;
            if (next.mov_path) next.export_media_path = next.mov_path;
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

export function openAiLayerSuggestDrawer({
    opener = document.activeElement,
    onGenerate = null,
    onApplyLayers = null,
} = {}) {
    const html = `
        <div class="plan-layer-form" data-ai-suggest-wrap>
            <div class="plan-layer-body">
                <p class="plan-layer-hint">Describe what highlights, callouts, or HyperFrame cards you want matched to the chapter transcript (.vtt) timestamps.</p>
                <label>Instruction
                    <textarea rows="3" data-ai-suggest-prompt placeholder="e.g. Add callout cards whenever voice engines, Ollama, or API keys are mentioned"></textarea>
                </label>
                <div class="plan-layer-row-head">
                    <button type="button" class="header-button primary" data-ai-suggest-run>Generate suggestions</button>
                    <span class="plan-layer-hint" data-ai-suggest-status></span>
                </div>
                <div class="plan-ai-suggest-list" data-ai-suggest-list></div>
            </div>
            <footer class="plan-layer-foot">
                <span class="plan-layer-spacer"></span>
                <button type="button" class="header-button" data-ai-suggest-cancel>Close</button>
                <button type="button" class="header-button primary" data-ai-suggest-add disabled>Add selected layers</button>
            </footer>
        </div>
    `;
    const shell = openDrawer({ title: 'AI Suggest Layers', opener, html, className: 'plan-layer-drawer' });
    const wrap = shell.drawer.querySelector('[data-ai-suggest-wrap]');
    const runBtn = wrap.querySelector('[data-ai-suggest-run]');
    const addBtn = wrap.querySelector('[data-ai-suggest-add]');
    const listEl = wrap.querySelector('[data-ai-suggest-list]');
    const statusEl = wrap.querySelector('[data-ai-suggest-status]');
    const promptEl = wrap.querySelector('[data-ai-suggest-prompt]');
    let generated = [];

    wrap.querySelector('[data-ai-suggest-cancel]')?.addEventListener('click', shell.close);
    runBtn?.addEventListener('click', async () => {
        if (!onGenerate) return;
        runBtn.disabled = true;
        addBtn.disabled = true;
        statusEl.textContent = 'Analyzing transcript cues...';
        listEl.innerHTML = '';
        try {
            const res = await onGenerate({ instruction: promptEl.value || '' });
            generated = Array.isArray(res?.layers) ? res.layers : [];
            statusEl.textContent = res?.summary || `${generated.length} suggestion(s) ready`;
            listEl.innerHTML = generated.map((ly, i) => `
                <label class="plan-ai-suggest-item">
                    <input type="checkbox" data-sug-idx="${i}" checked>
                    <span>
                        <strong>${esc(ly.name || ly.kind)}</strong>
                        <small>${Number(ly.start || 0).toFixed(2)}s for ${Number(ly.duration || 3).toFixed(1)}s (${esc(ly.kind)})</small>
                        <div class="plan-layer-hint">${esc(ly.cue_text || ly.text || '')}</div>
                    </span>
                </label>
            `).join('') || '<p class="plan-layer-hint">No matching transcript cues found. Try broader keywords.</p>';
            addBtn.disabled = generated.length === 0;
        } catch (err) {
            statusEl.textContent = err?.message || 'Could not generate suggestions.';
        } finally {
            runBtn.disabled = false;
        }
    });
    addBtn?.addEventListener('click', async () => {
        const picked = [...listEl.querySelectorAll('[data-sug-idx]:checked')].map((cb) => generated[Number(cb.dataset.sugIdx)]).filter(Boolean);
        if (!picked.length) return;
        await onApplyLayers?.(picked);
        shell.close();
    });
    return shell;
}

export function openContinuityQaDrawer({
    opener = document.activeElement,
    onRunQa = null,
    onJumpTime = null,
} = {}) {
    const html = `
        <div class="plan-layer-form" data-qa-wrap>
            <div class="plan-layer-body">
                <p class="plan-layer-hint">Inspect chapter loudness jumps, resolution consistency, blank leading frames, and caption coverage across the stitched stream.</p>
                <div class="plan-layer-row-head">
                    <button type="button" class="header-button primary" data-qa-run>Run Continuity QA</button>
                    <label class="plan-board-pop-check"><input type="checkbox" data-qa-ai> Include Astra summary</label>
                </div>
                <div class="plan-qa-results" data-qa-results></div>
            </div>
            <footer class="plan-layer-foot">
                <span class="plan-layer-spacer"></span>
                <button type="button" class="header-button" data-qa-close>Close</button>
            </footer>
        </div>
    `;
    const shell = openDrawer({ title: 'Stream Continuity QA', opener, html, className: 'plan-layer-drawer' });
    const wrap = shell.drawer.querySelector('[data-qa-wrap]');
    const runBtn = wrap.querySelector('[data-qa-run]');
    const aiCheck = wrap.querySelector('[data-qa-ai]');
    const resEl = wrap.querySelector('[data-qa-results]');
    wrap.querySelector('[data-qa-close]')?.addEventListener('click', shell.close);

    const runAudit = async () => {
        if (!onRunQa) return;
        runBtn.disabled = true;
        resEl.innerHTML = '<p class="plan-layer-hint">Probing chapters...</p>';
        try {
            const report = await onRunQa({ use_ai: Boolean(aiCheck?.checked) });
            const issues = Array.isArray(report?.issues) ? report.issues : [];
            const chapters = Array.isArray(report?.chapters) ? report.chapters : [];
            resEl.innerHTML = `
                <div class="plan-qa-summary">
                    <span class="plan-previz-badge ${report?.verdict === 'pass' ? 'is-ready' : 'is-warn'}">${esc(report?.verdict === 'pass' ? 'PASS' : 'NEEDS REVIEW')} · ${Number(report?.overall_score || 0)}/100</span>
                    <span>${esc(report?.summary || '')}</span>
                </div>
                ${issues.length ? `<h4>Findings (${issues.length})</h4><div class="plan-qa-issue-list">${issues.map((iss) => `
                    <div class="plan-qa-seg-row">
                        <div>
                            <strong>${esc(iss.chapter || 'Stream')}</strong>
                            <div class="plan-layer-hint">${esc(iss.detail || '')}</div>
                        </div>
                        <button type="button" class="header-button plan-previz-chip" data-qa-seek="${Number(iss.global_start_s || 0)}">Jump ${Number(iss.global_start_s || 0).toFixed(1)}s</button>
                    </div>
                `).join('')}</div>` : '<p class="plan-layer-hint">Zero loudness, blank-frame, or resolution issues detected.</p>'}
                ${chapters.length ? `<h4>Chapters (${chapters.length})</h4><div class="plan-qa-chapter-list">${chapters.map((ch) => `
                    <div class="plan-qa-seg-row">
                        <span>${esc(ch.title)}</span>
                        <span class="plan-layer-hint">${Number(ch.duration_s || 0).toFixed(1)}s${ch.mean_volume_db != null ? ` · ${ch.mean_volume_db} dB` : ''} · ${ch.cue_count || 0} cues</span>
                    </div>
                `).join('')}</div>` : ''}
            `;
            resEl.querySelectorAll('[data-qa-seek]').forEach((btn) => {
                btn.addEventListener('click', () => {
                    onJumpTime?.(Number(btn.dataset.qaSeek) || 0);
                });
            });
        } catch (err) {
            resEl.innerHTML = `<p class="plan-final-err">${esc(err?.message || 'Continuity QA failed.')}</p>`;
        } finally {
            runBtn.disabled = false;
        }
    };
    runBtn?.addEventListener('click', runAudit);
    runAudit();
    return shell;
}

export function openBrandKitDrawer({
    opener = document.activeElement,
    initialKit = {},
    initialProductionMode = '',
    onSave = null,
    onApplyAll = null,
} = {}) {
    const kit = {
        accent_color: initialKit.accent_color || '#f97316',
        font_family: initialKit.font_family || 'Quicksand, Inter, system-ui, sans-serif',
        intro_duration_s: Number(initialKit.intro_duration_s || 4.0),
        music_volume: Number(initialKit.music_volume != null ? initialKit.music_volume : 0.08),
    };
    const modeVal = ['presentation', 'cinematic_3d', 'hybrid'].includes(initialProductionMode) ? initialProductionMode : 'presentation';
    const html = `
        <form class="plan-layer-form" data-kit-form>
            <div class="plan-layer-body">
                <p class="plan-layer-hint">Configure production mode, accent styling, intro HyperFrame duration, and background music ducking across this project.</p>
                <label>Production mode
                    <select name="production_mode">
                        <option value="presentation"${modeVal === 'presentation' ? ' selected' : ''}>Presentation / Tutorial (HyperFrames + Screen Captures + Voice)</option>
                        <option value="hybrid"${modeVal === 'hybrid' ? ' selected' : ''}>Hybrid 3D + Presentation (Program MP4 + 3D Overlays + Optional Previz)</option>
                        <option value="cinematic_3d"${modeVal === 'cinematic_3d' ? ' selected' : ''}>Cinematic 3D / AI Video (Blender Previz + Veo / Gen Video)</option>
                    </select>
                </label>
                <div class="plan-layer-grid-2">
                    <label>Accent color
                        <input type="color" name="accent_color" value="${esc(kit.accent_color)}">
                    </label>
                    <label>Intro card length (s)
                        <input type="number" name="intro_duration_s" min="0.5" max="30" step="0.5" value="${kit.intro_duration_s.toFixed(1)}">
                    </label>
                </div>
                <label>Font family
                    <input type="text" name="font_family" value="${esc(kit.font_family)}" maxlength="120">
                </label>
                <label>Music bed default volume (%)
                    <input type="number" name="music_volume_pct" min="0" max="100" step="1" value="${Math.round(kit.music_volume * 100)}">
                </label>
                <p class="plan-layer-hint" data-kit-status></p>
            </div>
            <footer class="plan-layer-foot">
                <button type="button" class="header-button" data-kit-cancel>Cancel</button>
                <span class="plan-layer-spacer"></span>
                <button type="submit" class="header-button">Save defaults</button>
                <button type="button" class="header-button primary" data-kit-apply-all>Apply to all chapters</button>
            </footer>
        </form>
    `;
    const shell = openDrawer({ title: 'Project Brand Kit', opener, html, className: 'plan-layer-drawer' });
    const form = shell.drawer.querySelector('[data-kit-form]');
    const statusEl = form.querySelector('[data-kit-status]');
    const readValues = () => ({
        production_mode: form.elements.production_mode?.value || 'presentation',
        accent_color: form.elements.accent_color.value || '#f97316',
        font_family: form.elements.font_family.value.trim() || 'Quicksand, Inter, system-ui, sans-serif',
        intro_duration_s: Math.max(0.5, Math.min(30, Number(form.elements.intro_duration_s.value) || 4.0)),
        music_volume: Math.max(0, Math.min(1, (Number(form.elements.music_volume_pct.value) || 8) / 100)),
    });
    form.querySelector('[data-kit-cancel]')?.addEventListener('click', shell.close);
    form.addEventListener('submit', async (e) => {
        e.preventDefault();
        statusEl.textContent = 'Saving...';
        await onSave?.(readValues());
        statusEl.textContent = 'Saved defaults.';
    });
    form.querySelector('[data-kit-apply-all]')?.addEventListener('click', async () => {
        statusEl.textContent = 'Applying across chapters...';
        await onApplyAll?.(readValues());
        shell.close();
    });
    return shell;
}

export function openProgramRenderDrawer({
    opener = document.activeElement,
    title = 'Cutroom Program',
    productionMode = 'presentation',
    totalDuration = 0,
    currentDuration = 0,
    clipsCount = 0,
    chaptersCount = 1,
    hasBlender3d = false,
    preflight = null,
    onChangeProductionMode = null,
    onRunExport = null,
    onJumpTime = null,
    onOpenAiRender = null,
    toast = null,
} = {}) {
    const modeLabel = productionMode === 'hybrid'
        ? 'Hybrid 3D + Presentation'
        : productionMode === 'cinematic_3d'
            ? 'Cinematic 3D / AI Video'
            : 'Presentation / Tutorial';
    const issues = Array.isArray(preflight?.issues) ? preflight.issues : [];
    const html = `
        <div class="plan-program-render" data-program-render>
            <div class="plan-program-render-body">
                <div class="plan-program-render-mode-row">
                    <div>
                        <span class="plan-program-render-label">Production Mode</span>
                        <strong data-pr-mode-label>${esc(modeLabel)}</strong>
                    </div>
                    <select data-pr-mode-select aria-label="Production mode">
                        <option value="presentation"${productionMode === 'presentation' ? ' selected' : ''}>Presentation</option>
                        <option value="hybrid"${productionMode === 'hybrid' ? ' selected' : ''}>Hybrid 3D</option>
                        <option value="cinematic_3d"${productionMode === 'cinematic_3d' ? ' selected' : ''}>Cinematic 3D</option>
                    </select>
                </div>
                <div class="plan-program-render-preflight ${issues.length ? 'has-issues' : 'is-clean'}" data-pr-preflight>
                    <div class="plan-program-render-pf-head">
                        <span>${issues.length ? `Pre-Flight Check: ${issues.length} warning(s)` : 'Pre-Flight Check: Ready'}</span>
                        ${hasBlender3d ? '<span class="plan-preflight-pill">3D Alpha Overlays Ready</span>' : ''}
                    </div>
                    ${issues.length ? `<ul class="plan-program-render-issues">${issues.slice(0, 6).map((iss) => `
                        <li>
                            <span>[${esc(iss.code || 'check')}] ${esc(iss.detail || iss.message || '')}</span>
                            ${iss.time != null ? `<button type="button" class="header-button" data-pr-jump="${Number(iss.time) || 0}">Jump</button>` : ''}
                        </li>
                    `).join('')}</ul>` : '<p class="plan-layer-hint">All clips, audio tracks, HyperFrames, and 3D overlays resolved cleanly.</p>'}
                </div>
                <div class="plan-layer-grid-2">
                    <label>Render Scope
                        <select data-pr-scope>
                            <option value="current">Current view (${clipsCount} shot(s), ${Number(currentDuration || totalDuration || 0).toFixed(1)}s)</option>
                            ${chaptersCount > 1 ? `<option value="stream">Continuous Stream (${chaptersCount} chapters, ${Number(totalDuration || 0).toFixed(1)}s)</option>` : ''}
                        </select>
                    </label>
                    <label>Output Resolution
                        <select data-pr-res>
                            <option value="1280x720@25">720p HD (1280x720, 25fps)</option>
                            <option value="1920x1080@25">1080p Full HD (1920x1080, 25fps)</option>
                            <option value="1280x720@30">720p Smooth (1280x720, 30fps)</option>
                        </select>
                    </label>
                </div>
                <label class="plan-layer-check">
                    <input type="checkbox" data-pr-burn-cc>
                    Burn captions (.vtt) into MP4 (off by default; external .vtt sidecar always exported)
                </label>
                <div class="plan-program-render-progress" data-pr-progress hidden>
                    <div class="plan-program-render-bar"><span data-pr-bar style="width:0%"></span></div>
                    <p class="plan-layer-hint" data-pr-status>Preparing render...</p>
                </div>
                <div class="plan-program-render-result" data-pr-result hidden></div>
            </div>
            <footer class="plan-layer-foot">
                ${onOpenAiRender ? '<button type="button" class="header-button" data-pr-ai-render>Open AI Video Render</button>' : ''}
                <span class="plan-layer-spacer"></span>
                <button type="button" class="header-button" data-pr-cancel hidden>Cancel render</button>
                <button type="button" class="header-button" data-pr-close>Close</button>
                <button type="button" class="header-button primary" data-pr-start>Start Program Render (MP4)</button>
            </footer>
        </div>
    `;
    const shell = openDrawer({ title: `Program Render: ${title}`, opener, html, className: 'plan-layer-drawer plan-program-render-drawer' });
    const wrap = shell.drawer.querySelector('[data-program-render]');
    const modeSel = wrap.querySelector('[data-pr-mode-select]');
    const modeLbl = wrap.querySelector('[data-pr-mode-label]');
    const startBtn = wrap.querySelector('[data-pr-start]');
    const cancelBtn = wrap.querySelector('[data-pr-cancel]');
    const closeBtn = wrap.querySelector('[data-pr-close]');
    const aiBtn = wrap.querySelector('[data-pr-ai-render]');
    const progWrap = wrap.querySelector('[data-pr-progress]');
    const barEl = wrap.querySelector('[data-pr-bar]');
    const statusEl = wrap.querySelector('[data-pr-status]');
    const resultEl = wrap.querySelector('[data-pr-result]');

    closeBtn?.addEventListener('click', shell.close);
    cancelBtn?.addEventListener('click', async () => {
        cancelBtn.disabled = true;
        statusEl.textContent = 'Cancelling render...';
        await onCancelExport?.();
    });
    aiBtn?.addEventListener('click', () => { shell.close(); onOpenAiRender?.(); });
    wrap.querySelectorAll('[data-pr-jump]').forEach((btn) => {
        btn.addEventListener('click', () => {
            onJumpTime?.(Number(btn.dataset.prJump) || 0);
        });
    });
    modeSel?.addEventListener('change', async () => {
        const nextMode = modeSel.value;
        try {
            await onChangeProductionMode?.(nextMode);
            if (modeLbl) {
                modeLbl.textContent = nextMode === 'hybrid' ? 'Hybrid 3D + Presentation' : nextMode === 'cinematic_3d' ? 'Cinematic 3D / AI Video' : 'Presentation / Tutorial';
            }
            toast?.(`Switched production mode to ${nextMode}.`, 'success');
        } catch (err) {
            toast?.(err?.message || 'Could not update production mode.', 'error');
        }
    });

    startBtn?.addEventListener('click', async () => {
        if (!onRunExport) return;
        const scope = wrap.querySelector('[data-pr-scope]')?.value || 'current';
        const resVal = wrap.querySelector('[data-pr-res]')?.value || '1280x720@25';
        const [wh, fpsStr] = resVal.split('@');
        const [wStr, hStr] = wh.split('x');
        const burn_captions = Boolean(wrap.querySelector('[data-pr-burn-cc]')?.checked);
        startBtn.disabled = true;
        if (cancelBtn) { cancelBtn.hidden = !onCancelExport; cancelBtn.disabled = false; }
        progWrap.hidden = false;
        resultEl.hidden = true;
        statusEl.textContent = 'Starting Cutroom Program Render...';
        barEl.style.width = '12%';
        try {
            const out = await onRunExport({
                scope,
                width: Number(wStr) || 1280,
                height: Number(hStr) || 720,
                fps: Number(fpsStr) || 25,
                burn_captions,
                onProgress: (pct, msg) => {
                    barEl.style.width = `${Math.max(5, Math.min(100, Number(pct) || 10))}%`;
                    if (msg) statusEl.textContent = msg;
                },
            });
            barEl.style.width = '100%';
            statusEl.textContent = 'Program Render complete.';
            if (out?.url) {
                resultEl.hidden = false;
                resultEl.innerHTML = `
                    <div class="plan-program-render-links">
                        <a class="header-button primary" href="${esc(out.url)}" download="${esc(out.filename || 'program.mp4')}">Download MP4</a>
                        ${out.vtt_url ? `<a class="header-button" href="${esc(out.vtt_url)}" download>Download Captions (.vtt)</a>` : ''}
                    </div>
                `;
            }
        } catch (err) {
            statusEl.textContent = err?.message || 'Program Render failed.';
            toast?.(err?.message || 'Program Render failed.', 'error');
        } finally {
            startBtn.disabled = false;
            if (cancelBtn) cancelBtn.hidden = true;
        }
    });
    return shell;
}
