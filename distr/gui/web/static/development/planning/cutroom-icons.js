// Shared icon catalog, PowerPoint/Canva card renderer, and easing transitions for Cutroom elements.

const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

export const CUTROOM_ICONS = {
    key: '<circle cx="8" cy="15" r="4.5"/><path d="M11.5 11.5L20 3M17 6l3 3M15 8l2.5 2.5"/>',
    cpu: '<rect x="5" y="5" width="14" height="14" rx="2.5"/><rect x="9" y="9" width="6" height="6" rx="1"/><path d="M9 1v4M15 1v4M9 19v4M15 19v4M1 9h4M1 15h4M19 9h4M19 15h4"/>',
    bolt: '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>',
    spark: '<path d="M12 2l2.6 6.8L21 11.5l-6.4 2.7L12 21l-2.6-6.8L3 11.5l6.4-2.7L12 2z"/>',
    brain: '<circle cx="12" cy="12" r="9"/><path d="M8 12h8M12 8v8M9.2 9.2l5.6 5.6M14.8 9.2l-5.6 5.6"/>',
    wave: '<path d="M2 12h3M6 7v10M10 4v16M14 7v10M18 9v6M21 12h1"/>',
    sliders: '<path d="M4 6h16M4 12h16M4 18h16"/><circle cx="9" cy="6" r="2.2" fill="#0f172a"/><circle cx="15" cy="12" r="2.2" fill="#0f172a"/><circle cx="10" cy="18" r="2.2" fill="#0f172a"/>',
    swap: '<path d="M7 16l-4-4 4-4M3 12h14M17 8l4 4-4 4M21 12H7"/>',
    mail: '<rect x="2" y="4" width="20" height="16" rx="2.5"/><path d="M2 7l10 6.5L22 7"/>',
    server: '<rect x="3" y="3" width="18" height="7" rx="2"/><rect x="3" y="14" width="18" height="7" rx="2"/><circle cx="7" cy="6.5" r="1" fill="currentColor"/><circle cx="7" cy="17.5" r="1" fill="currentColor"/>',
    inbox: '<path d="M3 12l2-7h14l2 7v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-7z"/><path d="M3 12h5l2 3h4l2-3h5"/>',
    qr: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><path d="M14 14h3v3h-3zM18 18h3v3h-3zM14 20h2M20 14h1"/>',
    chat: '<path d="M21 11.5a8.5 8.5 0 0 1-8.5 8.5c-1.4 0-2.8-.3-4-1L3 20.5l1.6-4.8A8.5 8.5 0 1 1 21 11.5z"/>',
    link: '<path d="M10 13a5 5 0 0 0 7.1 0l2.8-2.8a5 5 0 0 0-7.1-7.1L11 4.8"/><path d="M14 11a5 5 0 0 0-7.1 0L4.1 13.8a5 5 0 0 0 7.1 7.1L13 19.2"/>',
    phone: '<rect x="6" y="2" width="12" height="20" rx="3"/><path d="M11 18h2"/>',
    shield: '<path d="M12 2l8 4v6c0 5.2-3.4 9.2-8 10.5C7.4 21.2 4 17.2 4 12V6l8-4z"/><path d="M9 12l2.2 2.2L15.5 10"/>',
    monitor: '<rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8M12 17v4"/>',
    zoom: '<circle cx="10.5" cy="10.5" r="7"/><path d="M16 16l5 5M10.5 7.5v6M7.5 10.5h6"/>',
    keyboard: '<rect x="2" y="5" width="20" height="14" rx="2.5"/><path d="M6 9h.01M10 9h.01M14 9h.01M18 9h.01M6 12.5h.01M10 12.5h.01M14 12.5h.01M18 12.5h.01M7 16h10"/>',
    screens: '<rect x="2" y="5" width="8.5" height="12" rx="1.5"/><rect x="13.5" y="3.5" width="8.5" height="7.5" rx="1.5"/><rect x="13.5" y="13.5" width="8.5" height="6" rx="1.5"/>',
    snippet: '<rect x="4" y="3" width="16" height="18" rx="2"/><path d="M8 8h8M8 12h8M8 16h5"/>',
    cloud: '<path d="M12 13v8M4 14.9A7 7 0 1 1 15.7 8h1.8a4.5 4.5 0 0 1 2.5 8.2"/><path d="M8.5 17L12 13.5 15.5 17"/>',
    grid: '<rect x="3" y="3" width="7.5" height="7.5" rx="1.5"/><rect x="13.5" y="3" width="7.5" height="7.5" rx="1.5"/><rect x="3" y="13.5" width="7.5" height="7.5" rx="1.5"/><rect x="13.5" y="13.5" width="7.5" height="7.5" rx="1.5"/>',
    mic: '<rect x="9" y="2" width="6" height="11" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v5M8 22h8"/>',
    file: '<path d="M6 2h9l5 5v15a1 1 0 0 1-1 1H6a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1z"/><path d="M14 2v6h6M9 13h6M9 17h4"/>',
    kanban: '<rect x="3" y="3" width="5" height="18" rx="1.5"/><rect x="10" y="3" width="5" height="12" rx="1.5"/><rect x="17" y="3" width="4" height="15" rx="1.5"/>',
    volume: '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/><path d="M15.5 8.5a5 5 0 0 1 0 7M18.8 5.5a9.5 9.5 0 0 1 0 13"/>',
    avatar: '<circle cx="12" cy="8.5" r="4.5"/><path d="M4 21c0-4 3.6-7 8-7s8 3 8 7"/>',
    upload: '<path d="M12 15V4M7.5 8.5L12 4l4.5 4.5"/><path d="M4 16v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3"/>',
    play: '<circle cx="12" cy="12" r="9.5"/><polygon points="10 8.2 16.8 12 10 15.8 10 8.2" fill="currentColor"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2.5"/>',
    chart: '<path d="M3 20h18"/><rect x="5" y="11" width="3.5" height="9" rx="1"/><rect x="10.25" y="6" width="3.5" height="14" rx="1"/><rect x="15.5" y="13" width="3.5" height="7" rx="1"/>',
    calendar: '<rect x="3" y="5" width="18" height="16" rx="2.5"/><path d="M3 10h18M8 2.5v4M16 2.5v4"/>',
    terminal: '<rect x="2.5" y="4" width="19" height="16" rx="2.5"/><path d="M7 10l3.5 2.5L7 15M12.5 15h4.5"/>',
    layers: '<polygon points="12 3 2 8.5 12 14 22 8.5 12 3"/><path d="M2 13.5L12 19l10-5.5"/>',
    compass: '<circle cx="12" cy="12" r="9.5"/><polygon points="15.5 8.5 13.4 13.4 8.5 15.5 10.6 10.6 15.5 8.5"/>',
    none: '',
};

export const TRANSITION_OPTIONS = [
    ['none', 'None'],
    ['fade', 'Fade'],
    ['slide-up', 'Slide up'],
    ['slide-down', 'Slide down'],
    ['slide-left', 'Slide left'],
    ['slide-right', 'Slide right'],
    ['pop', 'Pop'],
    ['zoom', 'Zoom'],
];

export const EXIT_TRANSITION_OPTIONS = [
    ['auto', 'Match entrance'],
    ['none', 'None'],
    ['fade', 'Fade out'],
    ['slide-up', 'Slide up'],
    ['slide-down', 'Slide down'],
    ['slide-left', 'Slide left'],
    ['slide-right', 'Slide right'],
    ['zoom', 'Zoom out'],
];

export function renderCardInnerHtml(layer) {
    const accent = String(layer.accent_color || '#f97316').trim();
    const iconKey = String(layer.icon || 'spark').trim();
    const svgInner = CUTROOM_ICONS[iconKey] || '';
    const styleKind = String(layer.card_style || 'tile').trim();
    const title = String(layer.title || layer.text || layer.name || 'Card').trim();
    const subtitle = String(layer.subtitle || '').trim();
    const svgHtml = svgInner
        ? `<svg class="shot-tl-card-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${svgInner}</svg>`
        : '';

    if (styleKind === 'row') {
        return `<div class="shot-tl-card is-style-row" style="--card-accent:${esc(accent)}">
            ${svgHtml ? `<span class="shot-tl-card-row-icon">${svgHtml}</span>` : ''}
            <span class="shot-tl-card-title">${esc(title)}</span>
            ${subtitle ? `<span class="shot-tl-card-pill">${esc(subtitle)}</span>` : ''}
        </div>`;
    }
    if (styleKind === 'emblem') {
        return `<div class="shot-tl-card is-style-emblem" style="--card-accent:${esc(accent)}">
            ${svgHtml ? `<div class="shot-tl-card-emblem">${svgHtml}</div>` : ''}
            <h3 class="shot-tl-card-title">${esc(title)}</h3>
            ${subtitle ? `<span class="shot-tl-card-pill">${esc(subtitle)}</span>` : ''}
        </div>`;
    }
    return `<div class="shot-tl-card is-style-tile" style="--card-accent:${esc(accent)}">
        ${svgHtml ? `<div class="shot-tl-card-icon">${svgHtml}</div>` : ''}
        <h3 class="shot-tl-card-title">${esc(title)}</h3>
        ${subtitle ? `<span class="shot-tl-card-pill">${esc(subtitle)}</span>` : ''}
    </div>`;
}

const easeOutCubic = (p) => 1 - Math.pow(1 - Math.max(0, Math.min(1, p)), 3);

export function computeLayerTransition(layer, localT, duration, stageScale = 1) {
    const defaultAnim = layer.kind === 'hyperframe' ? 'none' : 'fade';
    const enterAnim = String(layer.animation || defaultAnim);
    const exitRaw = String(layer.exit_animation || 'auto');
    const exitAnim = exitRaw === 'auto' ? (enterAnim === 'none' ? 'none' : 'fade') : exitRaw;

    const inDur = Math.min(Math.max(0.05, Number(layer.anim_in_s) || 0.45), duration * 0.45);
    const outDur = Math.min(Math.max(0.05, Number(layer.anim_out_s) || 0.35), duration * 0.40);

    const rawIn = enterAnim === 'none' ? 1 : Math.min(1, Math.max(0, localT) / inDur);
    const inK = easeOutCubic(rawIn);
    const rawOut = exitAnim === 'none' ? 1 : Math.min(1, Math.max(0, duration - localT) / outDur);
    const outK = easeOutCubic(rawOut);

    let shiftX = 0;
    let shiftY = 0;
    let scale = 1;
    let opacity = enterAnim === 'none' ? 1 : inK;
    if (exitAnim !== 'none') opacity = Math.min(opacity, outK);

    const px = (v) => v * Math.max(0.1, Number(stageScale) || 1);
    if (enterAnim === 'slide-up') shiftY += (1 - inK) * px(28);
    else if (enterAnim === 'slide-down') shiftY -= (1 - inK) * px(28);
    else if (enterAnim === 'slide-left') shiftX -= (1 - inK) * px(44);
    else if (enterAnim === 'slide-right') shiftX += (1 - inK) * px(44);
    else if (enterAnim === 'pop') scale *= 0.86 + 0.14 * inK;
    else if (enterAnim === 'zoom') scale *= 0.78 + 0.22 * inK;

    if (exitAnim === 'slide-up') shiftY -= (1 - outK) * px(22);
    else if (exitAnim === 'slide-down') shiftY += (1 - outK) * px(22);
    else if (exitAnim === 'slide-left') shiftX -= (1 - outK) * px(36);
    else if (exitAnim === 'slide-right') shiftX += (1 - outK) * px(36);
    else if (exitAnim === 'zoom') scale *= 0.90 + 0.10 * outK;

    return { opacity, shiftX, shiftY, scale };
}
