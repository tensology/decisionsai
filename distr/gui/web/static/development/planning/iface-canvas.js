// Planning board. The host supplies the graph and persists edits and viewport state.
import { SHAPE_KIND, layoutIface, storyboardOrder, NODE } from './iface-model.js?v=20261212-still-fades';
import { shapeGlyph } from './flow-nodes.js?v=20261212-still-fades';
import { esc, availableBottom } from './canvas-chrome.js?v=20261103-ifaces3';

const MIN_ZOOM = 0.05, MAX_ZOOM = 2;
const STAR_PATH = 'M8 1.8l1.9 3.9 4.3.6-3.1 3 .7 4.3L8 11.6l-3.8 2 .7-4.3-3.1-3 4.3-.6z';
const icon = (d) => `<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false"><path d="${d}" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

// Storyboard shot cards (isStoryboard boards only) also take: onReorder(orderedKeys), onOpenShot(node),
// focusKey. Each returns a promise; a rejection rolls the card back (the host shows the error).
// opts: { model, aspect, view, selectedKey, pinned, canUndo, canRedo, onAddPage, onUndo, onRedo, onRebuild, onOpen(node),
//         onSelect(node|null), onViewChange(view), onPin(nodes), panelHtml(node) -> trusted html, onPanel(panelEl, node) }
export function createIfaceCanvas(opts) {
    const { model } = opts;
    const isStoryboard = Boolean(opts.isStoryboard) || (model.nodes.length > 0 && model.nodes.some((n) => /^\/shot\//i.test(n.route || '') || /^shot_/i.test(n.screenKey || n.key || '')));
    const itemNoun = isStoryboard ? 'shot' : 'page';
    const isShotNode = (n) => /^\/shot\//i.test(n?.route || '') || /^shot_/i.test(n?.screenId || '') || n?.kind === 'shot';
    // Storyboard boards lay frames out as one left-to-right strip; web sitemap boards keep the free-form map.
    const isFrameNode = (n) => isShotNode(n) || /^shot_/i.test(n?.screenKey || '');
    const stripMode = isStoryboard && model.nodes.some(isFrameNode);
    const isFrame = (n) => stripMode && isFrameNode(n) && n.kind !== 'endpoint';
    const pins = { ...(opts.pinned || {}) };
    let layout = layoutIface(model, { aspect: opts.aspect || 1.6, pinned: pins, strip: stripMode });
    let view = opts.view || null;
    let selectedKey = opts.selectedKey && model.byKey.get(opts.selectedKey) ? opts.selectedKey : null;
    const el = document.createElement('div');
    el.className = `erd-editor iface-canvas${stripMode ? ' iface-strip' : ''}`;
    el.innerHTML = `<div class="erd-body">
        <div class="erd-viewport iface-viewport" tabindex="0" role="application" aria-label="${isStoryboard ? 'Storyboard' : 'Interfaces'} canvas: arrow keys pan, plus and minus zoom, Tab to the ${itemNoun}s${layout.large ? ', then use arrow keys to browse' : ''}">
            <div class="erd-stage"><svg class="erd-lines iface-lines" aria-hidden="true"></svg><div class="iface-lanes"></div><div class="erd-nodes iface-nodes" role="list" aria-label="${isStoryboard ? 'Shots' : 'Pages'}"></div></div>
        </div>
        ${stripMode ? `<button type="button" class="iface-strip-arrow iface-strip-prev" data-strip="-1" aria-label="Scroll frames left" title="Scroll frames left" hidden>${icon('M10 3 5 8l5 5')}</button><button type="button" class="iface-strip-arrow iface-strip-next" data-strip="1" aria-label="Scroll frames right" title="Scroll frames right" hidden>${icon('M6 3l5 5-5 5')}</button>` : ''}
        <div class="erd-dock erd-dock-left iface-dock" role="toolbar" aria-label="Edit ${itemNoun}s">
            <span data-iface="finder-slot"></span>
            <button type="button" class="erd-dock-button erd-dock-wide" data-iface="add-page" aria-label="Add ${itemNoun}" title="Add ${itemNoun}">${icon('M8 3v10M3 8h10')}<span class="erd-dock-label">Add ${itemNoun}</span></button>
            <button type="button" class="erd-dock-button" data-iface="add-assets" aria-label="Attach project files" title="Attach project files">${icon('M8 10V2m-3 3 3-3 3 3M3 10v4h10v-4')}</button>
            <button type="button" class="erd-dock-button" data-iface="add-endpoint" aria-label="Add endpoint" title="Add endpoint"${isStoryboard ? ' hidden' : ''}>${icon('M5.5 4 2 8l3.5 4m5-8L14 8l-3.5 4M9 3 7 13')}</button>
            <span class="erd-dock-divider" aria-hidden="true"></span>
            <button type="button" class="erd-dock-button" data-iface="undo" aria-label="Undo" title="Undo (⌘Z)">${icon('M6 4 3 7l3 3M3.5 7H10a3 3 0 0 1 0 6H8')}</button>
            <button type="button" class="erd-dock-button" data-iface="redo" aria-label="Redo" title="Redo (⇧⌘Z)">${icon('M10 4l3 3-3 3M12.5 7H6a3 3 0 0 0 0 6h2')}</button>
            <span data-iface="advanced-slot"></span>
            <span class="erd-dock-divider" data-iface="count-divider" hidden aria-hidden="true"></span>
            <span class="iface-map-status" data-iface="page-count" hidden></span>
        </div>
        <div class="erd-dock erd-dock-right" role="toolbar" aria-label="Zoom">
            <button type="button" class="erd-dock-button erd-zoom-100" data-iface="reset-zoom" aria-label="Reset zoom" title="Reset zoom to 100%"><svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false"><circle cx="6.5" cy="6.5" r="4.1" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M9.7 9.7 13 13" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/><text x="6.5" y="7.7" text-anchor="middle" font-size="3.2" font-weight="700" fill="currentColor" stroke="none">100</text></svg></button>
            <button type="button" class="erd-dock-button" data-iface="zoom-out" aria-label="Zoom out" title="Zoom out">${icon('M3.5 8h9')}</button>
            <output class="erd-zoom" aria-live="polite" title="Zoom level">100%</output>
            <button type="button" class="erd-dock-button" data-iface="zoom-in" aria-label="Zoom in" title="Zoom in">${icon('M8 3.5v9M3.5 8h9')}</button>
            <span class="erd-dock-divider" aria-hidden="true"></span>
            <button type="button" class="erd-dock-button erd-dock-wide" data-iface="fit" aria-label="Fit to view" title="Fit to view"><span class="erd-dock-label erd-dock-label-keep">Fit</span></button>
            <button type="button" class="erd-dock-button erd-dock-wide" data-iface="tidy" aria-label="Tidy layout" title="Reset dragged cards to organized bands">${icon('M2.5 3.5h4.5v4H2.5zM9 3.5h4.5v4H9zM2.5 9.5h4.5v4H2.5zM9 9.5h4.5v4H9z')}<span class="erd-dock-label erd-dock-label-keep">Tidy</span></button>
        </div>
        <div class="iface-minimap" aria-label="${isStoryboard ? 'Storyboard' : 'Sitemap'} minimap" title="Click or drag to pan">
            <canvas width="180" height="112"></canvas>
        </div>
        <aside class="erd-panel iface-panel" aria-label="${isStoryboard ? 'Shot' : 'Page'} details" hidden></aside>
    </div>`;
    const $ = (s) => el.querySelector(s);
    const viewport = $('.erd-viewport'), stage = $('.erd-stage'), nodesEl = $('.iface-nodes'), lanesEl = $('.iface-lanes'), lines = $('.iface-lines'), panel = $('.iface-panel');
    const dock = $('.iface-dock');
    const minimapWrap = $('.iface-minimap');
    const minimapCanvas = minimapWrap?.querySelector('canvas');
    let selectedEdge = null;

    // ---- nodes, lanes, edges ---------------------------------------------------------
    const allShotsInPublic = model.nodes.length > 0 && model.nodes.filter((n) => n.lane === 'public').every(isShotNode);
    lanesEl.innerHTML = layout.lanes.map((l) => {
        const laneLabel = (l.id === 'public' && allShotsInPublic) ? 'Storyboard Shots' : l.label;
        return `<section class="iface-lane" data-lane="${esc(l.id)}" style="transform: translate(${l.x}px, ${l.y - 4}px); width: ${l.w}px; height: ${l.h}px"><h3>${esc(laneLabel)} <small>${l.count}</small></h3></section>`;
    }).join('');
    // Strip boards: frame order is the strip order (manual order, else board text order), never alphabetical.
    const roving = layout.large || layout.strip;
    const sequence = () => (layout.strip ? storyboardOrder(model.nodes)
        : (layout.large ? [...model.nodes].sort((a, b) => a.y - b.y || a.x - b.x) : model.nodes));
    let orderedNodes = sequence();
    const lastCardBottom = orderedNodes.reduce((bottom, node) => Math.max(bottom, node.y + node.h), 0);
    const frameNo = (n) => orderedNodes.indexOf(n) + 1;
    // Frame cards show only the thumbnail; the shot is announced through aria-label/title instead of visible text.
    const frameLabel = (n) => `frame ${frameNo(n)}: ${n.label}`;
    let activeKey = selectedKey || orderedNodes[0]?.key;
    const liveStencilHtmlByKey = new Map();
    const miniStencilHtml = (n) => {
        if (isShotNode(n) && (n.shot?.thumb || n.shot?.image)) {
            const frameSrc = n.shot.thumb || n.shot.image;
            return `<img class="iface-shot iface-shot-frame iface-shot-current" alt="" decoding="async" loading="lazy" draggable="false" src="${esc(frameSrc)}"${n.shot?.captured_at ? ` title="Shot frame ${esc(n.shot.captured_at)}"` : ''}>`;
        }
        if (n.shot?.stencil) {
            return `<img class="iface-shot iface-stencil-thumb" alt="" decoding="async" loading="lazy" draggable="false" src="${esc(n.shot.stencil)}"${n.shot?.captured_at ? ` title="Stencil captured ${esc(n.shot.captured_at)}"` : ''}>`;
        }
        if (typeof opts.stencilPreviewHtml === 'function' && n.screenId) {
            const html = opts.stencilPreviewHtml(n);
            if (html) {
                liveStencilHtmlByKey.set(n.key, html);
                return `<div class="iface-stencil-mini-wrap" aria-hidden="true"><iframe class="iface-stencil-mini-frame" sandbox="" tabindex="-1" loading="lazy" scrolling="no" data-mini-stencil-key="${esc(n.key)}"></iframe></div>`;
            }
        }
        const blocks = Array.isArray(n.stencilBlocks) && n.stencilBlocks.length
            ? n.stencilBlocks
            : [{ type: 'header', label: '' }, { type: 'heading', label: n.label || '' }, { type: 'card', label: '' }, { type: 'footer', label: '' }];
        const hasFooter = blocks.some((b) => b.type === 'footer');
        const body = blocks.filter((b) => b.type !== 'footer').slice(0, 7).map((b) => {
            if (b.type === 'header' || b.type === 'nav') return `<div class="ms-header"><i></i><span></span><span></span></div>`;
            if (b.type === 'hero') return `<div class="ms-hero">${b.label ? `<span>${esc(b.label)}</span>` : '<i></i>'}</div>`;
            if (b.type === 'heading') return `<div class="ms-heading">${esc(b.label || n.label || '')}</div>`;
            if (b.type === 'input' || b.type === 'textarea' || b.type === 'select') return `<div class="ms-input">${esc(b.label || '')}</div>`;
            if (b.type === 'button') return `<div class="ms-button">${esc(b.label || 'Action')}</div>`;
            if (b.type === 'image') return `<div class="ms-image"></div>`;
            if (b.type === 'table' || b.type === 'list') return `<div class="ms-list"><i></i><i></i><i></i></div>`;
            return `<div class="ms-card">${b.label ? `<span>${esc(b.label)}</span>` : '<i></i><i></i>'}</div>`;
        }).join('');
        const footer = hasFooter ? '<div class="ms-footer"></div>' : '';
        return `<div class="iface-mini-stencil" aria-hidden="true">${body}${footer}</div>`;
    };
    nodesEl.innerHTML = orderedNodes.map((n) => {
        const part = n.lane === 'ajax' || n.kind === 'endpoint';
        const isFrameCard = isFrame(n);
        const comment = !isFrameCard && n.note && n.kind !== 'endpoint' ? `<small class="iface-note" title="${esc(n.note)}">${esc(n.note)}</small>` : '';
        const thumb = part || n.quiet || n.lane === 'guidance' ? '' : miniStencilHtml(n);
        const method = part && n.method ? `<span class="iface-part-method">${esc(n.method)}</span>` : '';
        const route = esc(n.route || (n.lane === 'guidance' ? 'guidance' : 'no route'));
        const endpoint = n.kind === 'endpoint';
        const kind = part ? (n.kind === 'endpoint' ? 'Endpoint' : 'Part') : (SHAPE_KIND[n.shape] || 'Page');
        const access = n.access || 'public';
        const accessOpen = access === 'public';
        // Only show a subtle padlock on login-protected pages; public pages need no mystery open circle.
        const accessMark = accessOpen ? '' : `<span class="plan-sitemap-access" data-open="false" title="Needs a login"><svg viewBox="0 0 16 16" aria-hidden="true"><rect x="3.25" y="7" width="9.5" height="6.25" rx="1.2" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M5.5 7V5.1a2.5 2.5 0 0 1 5 0V7" fill="none" stroke="currentColor" stroke-width="1.5"/></svg></span>`;
        const shotTitle = n.shot?.captured_at ? ` title="Captured ${esc(n.shot.captured_at)}"` : '';
        return `<div class="erd-table iface-node${part ? ' iface-part' : ''}${n.kind === 'endpoint' ? ' iface-endpoint' : ''}${n.quiet ? ' iface-node-quiet' : ''}${n.key === selectedKey ? ' selected' : ''}${n.pinned ? ' iface-pinned' : ''}" role="listitem" tabindex="${roving && n.key !== activeKey ? -1 : 0}" data-node="${esc(n.key)}" data-shape="${esc(n.shape)}" data-shape-source="${n.shapeSource}" data-lane="${esc(n.lane)}" data-kind="${esc(n.kind || '')}" data-screen-key="${esc(n.screenKey || '')}" data-access="${esc(access)}" data-outline="${n.screenId ? 'yes' : 'no'}" data-page-state="${esc(n.state || 'normal')}"
            ${isFrame(n) ? ` title="${esc(frameLabel(n))}"` : ''} aria-label="${isFrame(n) ? esc(frameLabel(n)) : esc(`${n.label}${n.method ? `, ${n.method}` : ''}${n.route ? `, ${n.route}` : ''}${n.note ? `. ${n.note}` : ''}. ${kind}${accessOpen ? ', open' : ', needs a login'}${n.screenId ? '' : ', no page outline yet'}. Enter opens.`)}"
            style="transform: translate(${n.x}px, ${n.y}px); width: ${n.w}px; height: ${n.h}px">
            ${isFrameCard ? '' : `<header class="erd-table-head iface-node-head"><span class="iface-glyph" title="${esc(kind)}${n.shapeSource === 'default' ? ' (default)' : ''}">${shapeGlyph(n.shape)}</span><strong title="${esc(n.label)}">${esc(n.label)}</strong>${accessMark}</header>`}
            ${endpoint ? '' : method}${thumb}${comment}${isFrameCard ? '' : `<small class="iface-route" title="${esc(n.route)}">${endpoint ? `${method}<span class="iface-endpoint-path">${route}</span>` : route}</small>`}
            ${opts.onConnect && n.screenId ? `<button type="button" class="iface-port" data-wire-source aria-label="Drag to link from ${esc(n.label)}" title="Drag to link to another page">+</button>` : ''}
        </div>`;
    }).join('');
    if (liveStencilHtmlByKey.size) {
        nodesEl.querySelectorAll('iframe[data-mini-stencil-key]').forEach((frame) => {
            const html = liveStencilHtmlByKey.get(frame.dataset.miniStencilKey);
            if (html) frame.srcdoc = html;
        });
    }
    const byKeyEl = new Map([...nodesEl.querySelectorAll('[data-node]')].map((n) => [n.dataset.node, n]));
    function setActivePage(key) {
        if (!roving || key === activeKey) return;
        const previous = byKeyEl.get(activeKey);
        if (previous) previous.tabIndex = -1;
        byKeyEl.get(key).tabIndex = 0;
        activeKey = key;
    }
    const port = (n, tx, ty) => {
        const cx = n.x + n.w / 2, cy = n.y + n.h / 2;
        const dx = tx - cx, dy = ty - cy;
        if (Math.abs(dx) >= Math.abs(dy)) return [dx >= 0 ? n.x + n.w : n.x, cy];
        return [cx, dy >= 0 ? n.y + n.h : n.y];
    };
    const hits = (x1, y1, x2, y2, skip) => {
        const left = Math.min(x1, x2), right = Math.max(x1, x2), top = Math.min(y1, y2), bottom = Math.max(y1, y2);
        const pad = 6;
        for (const node of model.nodes) {
            if (skip.has(node.key)) continue;
            const nx = node.x - pad, ny = node.y - pad, nw = node.w + pad * 2, nh = node.h + pad * 2;
            if (x1 === x2) {
                if (x1 >= nx && x1 <= nx + nw && bottom >= ny && top <= ny + nh) return true;
            } else if (y1 === y2) {
                if (y1 >= ny && y1 <= ny + nh && right >= nx && left <= nx + nw) return true;
            }
        }
        return false;
    };
    const orthogonal = (x1, y1, x2, y2, skip) => {
        const midX = (x1 + x2) / 2, midY = (y1 + y2) / 2;
        const candidates = [];
        const offsets = [0, 28, -28, 56, -56, 84, -84, 120, -120, 160, -160];
        for (const off of offsets) {
            const mx = midX + off;
            if (!hits(x1, y1, mx, y1, skip) && !hits(mx, y1, mx, y2, skip) && !hits(mx, y2, x2, y2, skip)) {
                candidates.push(`M${x1},${y1} H${mx} V${y2} H${x2}`);
                break;
            }
        }
        if (candidates.length) return candidates[0];
        for (const off of offsets) {
            const my = midY + off;
            if (!hits(x1, y1, x1, my, skip) && !hits(x1, my, x2, my, skip) && !hits(x2, my, x2, y2, skip)) {
                return `M${x1},${y1} V${my} H${x2} V${y2}`;
            }
        }
        return `M${x1},${y1} L${x2},${y2}`;
    };
    // Strip boards: one display-only connector between each pair of consecutive frames, derived from the current
    // frame order (nothing is written to flow-meta). A real link already joining that pair is drawn as the one line.
    function sequenceEdges() {
        const frames = storyboardOrder(model.nodes).filter(isFrame);
        const derived = [], joined = new Set();
        for (let i = 1; i < frames.length; i += 1) {
            const a = frames[i - 1], b = frames[i];
            const link = model.edges.find((e) => !e.chrome && e.kind !== 'parent' && ((e.from === a.key && e.to === b.key) || (e.from === b.key && e.to === a.key)));
            if (link) joined.add(link);
            else derived.push({ from: a.key, to: b.key, kind: 'sequence', label: '', journey: false, derived: true });
        }
        return { derived, joined };
    }
    function drawEdges() {
        const { derived, joined } = layout.strip ? sequenceEdges() : { derived: [], joined: new Set() };
        const directions = new Set(model.edges.filter(edge => edge.kind !== 'parent').map(({ from, to }) => JSON.stringify([from, to])));
        lines.setAttribute('width', String(layout.width + 40));
        lines.setAttribute('height', String(layout.height + 40));
        lines.innerHTML = `<defs><marker id="iface-arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="currentColor"/></marker></defs>` +
            [...model.edges, ...derived].map((e, idx) => {
                const a = model.byKey.get(e.from), b = model.byKey.get(e.to);
                if (!a || !b) return '';
                let [x1, y1] = port(a, b.x + b.w / 2, b.y + b.h / 2);
                let [x2, y2] = port(b, a.x + a.w / 2, a.y + a.h / 2);
                const horizontal = x1 === a.x || x1 === a.x + a.w;
                if (e.kind !== 'parent' && directions.has(JSON.stringify([e.to, e.from]))) {
                    if (horizontal) { const offset = Math.sign(x2 - x1) * 13; y1 += offset; y2 += offset; }
                    else { const offset = Math.sign(y2 - y1) * 13; x1 += offset; x2 += offset; }
                }
                const skip = new Set([a.key, b.key]);
                const blocked = (x1 === x2 || y1 === y2) && hits(x1, y1, x2, y2, skip);
                const d = e.kind === 'parent' || blocked
                    ? orthogonal(x1, y1, x2, y2, skip)
                    : curve(x1, y1, x2, y2, horizontal);
                const isSelected = selectedEdge && selectedEdge.from === e.from && selectedEdge.to === e.to;
                return `<g class="iface-edge${e.chrome ? ' iface-edge-chrome' : ''}${isSelected ? ' selected' : ''}" ${e.derived ? '' : `data-edge-index="${idx}" `}${joined.has(e) ? 'data-seq="true" ' : ''}data-kind="${esc(e.kind)}" data-from="${esc(e.from)}" data-to="${esc(e.to)}" data-chrome="${e.chrome ? 'yes' : 'no'}"><path class="iface-edge-hit" d="${d}"/><path class="erd-line" d="${d}" marker-end="url(#iface-arrow)"/>${e.label ? `<text x="${(x1 + x2) / 2}" y="${(y1 + y2) / 2 - 6}">${esc(e.label)}</text>` : ''}</g>`;
            }).join('');
        labelsPlaced = false;
        return [...lines.querySelectorAll('.iface-edge')];
    }
    let labelsPlaced = false;
    let edges = drawEdges();
    const canFilterLinks = edges.some((edge) => edge.dataset.kind !== 'sequence');
    function setAllLinks(show) {
        lines.classList.toggle('selected-links-only', canFilterLinks && !show);
    }
    setAllLinks(opts.showAllLinks !== false);

    // Keep reciprocal and dense-hub captions distinct without changing navigation paths.
    function placeEdgeLabels() {
        if (labelsPlaced || !el.isConnected) return;
        const occupied = model.nodes.map((n) => ({ x: n.x - 4, y: n.y - 4, width: n.w + 8, height: n.h + 8 }));
        const overlaps = (a, b) => a.x < b.x + b.width + 4 && a.x + a.width + 4 > b.x && a.y < b.y + b.height + 4 && a.y + a.height + 4 > b.y;
        for (const text of lines.querySelectorAll('.iface-edge text')) {
            const path = text.parentElement.querySelector('path');
            const length = path.getTotalLength();
            const start = path.getPointAtLength(0), end = path.getPointAtLength(length);
            const normal = { x: -(end.y - start.y) / (length || 1), y: (end.x - start.x) / (length || 1) };
            const original = text.getBBox();
            const dx = original.x - Number(text.getAttribute('x')), dy = original.y - Number(text.getAttribute('y'));
            let placed = false;
            for (const offset of [0, 16, -16, 32, -32, 48, -48, 64, -64, 80, -80]) {
                for (const fraction of [.5, .4, .6, .3, .7, .2, .8]) {
                    const point = path.getPointAtLength(length * fraction);
                    const x = point.x + normal.x * offset, y = point.y + normal.y * offset - 6;
                    const box = { x: x + dx, y: y + dy, width: original.width, height: original.height };
                    if (occupied.some((other) => overlaps(box, other))) continue;
                    text.setAttribute('x', String(x)); text.setAttribute('y', String(y));
                    occupied.push(box); placed = true; break;
                }
                if (placed) break;
            }
            // No clear spot: leave the line unlabelled rather than stack text on a card or another label.
            if (placed) text.removeAttribute('visibility');
            else text.setAttribute('visibility', 'hidden');
        }
        labelsPlaced = true;
    }

    // ---- minimap ------------------------------------------------------------------------
    let minimapTransform = null;
    function drawMinimap() {
        if (!minimapCanvas || !view) return;
        const ctx = minimapCanvas.getContext('2d');
        if (!ctx) return;
        const mw = minimapCanvas.width, mh = minimapCanvas.height;
        ctx.clearRect(0, 0, mw, mh);
        const b = contentBounds();
        const pad = 16;
        const worldW = Math.max(1, b.w + pad * 2), worldH = Math.max(1, b.h + pad * 2);
        const scale = Math.min((mw - 8) / worldW, (mh - 8) / worldH);
        const ox = (mw - worldW * scale) / 2 - (b.x - pad) * scale;
        const oy = (mh - worldH * scale) / 2 - (b.y - pad) * scale;
        minimapTransform = { scale, ox, oy };
        const laneColors = { public: '#64748b', auth: '#a78bfa', app: '#38bdf8', backend: '#f59e0b', ajax: '#475569', guidance: '#334155' };
        for (const n of model.nodes) {
            const x = n.x * scale + ox, y = n.y * scale + oy;
            const w = Math.max(3, n.w * scale), h = Math.max(2, n.h * scale);
            ctx.fillStyle = n.key === selectedKey ? '#f97316' : (laneColors[n.lane] || '#64748b');
            ctx.globalAlpha = n.key === selectedKey ? 1 : 0.72;
            ctx.fillRect(x, y, w, h);
        }
        ctx.globalAlpha = 1;
        const vw = viewport.clientWidth || 800, vh = viewport.clientHeight || 500;
        const vx = (-view.x / view.zoom) * scale + ox;
        const vy = (-view.y / view.zoom) * scale + oy;
        const vrw = (vw / view.zoom) * scale;
        const vrh = (vh / view.zoom) * scale;
        ctx.strokeStyle = '#f97316';
        ctx.fillStyle = 'rgba(249, 115, 22, 0.14)';
        ctx.lineWidth = 1.5;
        ctx.fillRect(vx, vy, vrw, vrh);
        ctx.strokeRect(vx, vy, vrw, vrh);
    }
    if (minimapCanvas) {
        let miniDrag = false;
        const panFromMini = (e) => {
            if (!minimapTransform || !view) return;
            const r = minimapCanvas.getBoundingClientRect();
            const mx = (e.clientX - r.left) * (minimapCanvas.width / r.width);
            const my = (e.clientY - r.top) * (minimapCanvas.height / r.height);
            const wx = (mx - minimapTransform.ox) / minimapTransform.scale;
            const wy = (my - minimapTransform.oy) / minimapTransform.scale;
            const vw = viewport.clientWidth || 800, vh = viewport.clientHeight || 500;
            panTo(vw / 2 - wx * view.zoom, vh / 2 - wy * view.zoom);
        };
        minimapCanvas.addEventListener('pointerdown', (e) => {
            if (e.button !== 0) return;
            e.stopPropagation();
            miniDrag = true;
            minimapCanvas.setPointerCapture(e.pointerId);
            panFromMini(e);
        });
        minimapCanvas.addEventListener('pointermove', (e) => { if (miniDrag) panFromMini(e); });
        minimapCanvas.addEventListener('pointerup', () => { miniDrag = false; });
        minimapCanvas.addEventListener('pointercancel', () => { miniDrag = false; });
    }

    // ---- view ---------------------------------------------------------------------------
    function applyView() {
        stage.style.transform = `translate(${view.x}px, ${view.y}px) scale(${view.zoom})`;
        const grid = 22 * view.zoom;
        viewport.style.backgroundSize = `${grid}px ${grid}px`;
        viewport.style.backgroundPosition = `${view.x % grid}px ${view.y % grid}px`;
        viewport.classList.toggle('iface-grid-quiet', view.zoom < 0.4);
        $('.erd-zoom').textContent = `${Math.round(view.zoom * 100)}%`;
        drawMinimap();
        updateStripArrows();
        opts.onViewChange?.(view);
    }
    // Left/right buttons appear only while more frames lie beyond that edge of the view.
    function updateStripArrows() {
        if (!layout.strip || !view) return;
        const b = contentBounds(), vw = viewport.clientWidth || 0;
        const prev = $('[data-strip="-1"]'), next = $('[data-strip="1"]');
        if (prev) prev.hidden = !(b.x * view.zoom + view.x < -1);
        if (next) next.hidden = !((b.x + b.w) * view.zoom + view.x > vw + 1);
    }
    function avoidMinimap(x, y, zoom, b) {
        if (!minimapWrap || getComputedStyle(minimapWrap).display === 'none') return [x, y];
        const vr = viewport.getBoundingClientRect();
        const mr = minimapWrap.getBoundingClientRect();
        if (!vr.width || !mr.width) return [x, y];
        const miniLeft = mr.left - vr.left;
        const miniTop = mr.top - vr.top;
        const gap = 14;
        const right = (b.x + b.w) * zoom + x;
        const bottom = (b.y + b.h) * zoom + y;
        if (right > miniLeft - gap && bottom > miniTop - gap) {
            const shiftLeft = right - (miniLeft - gap);
            const leftAfter = b.x * zoom + (x - shiftLeft);
            if (leftAfter >= 16) {
                x -= shiftLeft;
            } else {
                const shiftUp = bottom - (miniTop - gap);
                const topAfter = b.y * zoom + (y - shiftUp);
                if (topAfter >= 16) y -= shiftUp;
            }
        }
        return [x, y];
    }
    function stripCenterY(zoom, b) {
        const vh = readableHeight();
        const topPad = 40;
        const avail = Math.max(1, vh - topPad);
        return topPad + (avail - b.h * zoom) / 2 - b.y * zoom;
    }
    let fitted = null;
    function fit({ floor = 0 } = {}) {
        const vw = viewport.clientWidth || 800, vh = readableHeight();
        const b = { x: -14, y: -4, w: layout.width + 28, h: layout.height + 18 };
        const fittedZoom = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, Math.min((vw - 40) / b.w, (vh - 40) / b.h, 1)));
        const zoom = Math.min(MAX_ZOOM, Math.max(fittedZoom, floor));
        let x = (vw - b.w * zoom) / 2 - b.x * zoom;
        let y = layout.strip ? stripCenterY(zoom, contentBounds()) : Math.max(16, (vh - b.h * zoom) / 2) - b.y * zoom;
        if (!layout.strip) [x, y] = avoidMinimap(x, y, zoom, contentBounds());
        view = { zoom, x, y };
        fitted = floor ? null : view;
        applyView();
        return zoom;
    }
    // Use card bounds so a small board can open at readable size.
    function contentBounds() {
        let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
        const include = (x, y, w, h) => {
            if (!Number.isFinite(x) || !Number.isFinite(y)) return;
            minX = Math.min(minX, x);
            minY = Math.min(minY, y);
            maxX = Math.max(maxX, x + (Number(w) || 0));
            maxY = Math.max(maxY, y + (Number(h) || 0));
        };
        for (const node of model.nodes || []) include(node.x, node.y, node.w, node.h);
        if (!Number.isFinite(minX)) return { x: -14, y: -4, w: (layout.width || 0) + 28, h: (layout.height || 0) + 18 };
        return { x: minX, y: minY, w: Math.max(1, maxX - minX), h: Math.max(1, maxY - minY) };
    }
    function initialView() {
        if (!el.isConnected) return;
        const vw = viewport.clientWidth || 0;
        if (!vw) {
            requestAnimationFrame(() => { if (!view) initialView(); });
            return;
        }
        const b = contentBounds();
        const vh = readableHeight();
        const pad = 24;
        // A frame strip opens at readable size from the first frame; it scrolls sideways when it is wider than the view.
        const zoom = layout.strip ? 1 : Math.min(1, Math.max(layout.large ? 0.82 : 0.55, Math.min((vw - pad * 2) / b.w, (vh - pad * 2) / b.h)));
        let x = (b.w * zoom + pad * 2 <= vw)
            ? (vw - b.w * zoom) / 2 - b.x * zoom
            : pad - b.x * zoom;
        let y = layout.strip ? stripCenterY(zoom, b) : Math.max(64, (vh - b.h * zoom) / 2) - b.y * zoom;
        if (!layout.strip) {
            [x, y] = avoidMinimap(x, y, zoom, b);
        }
        view = { zoom, x, y };
        fitted = null;
        applyView();
    }
    function zoomAt(factor, cx = (viewport.clientWidth || 800) / 2, cy = (viewport.clientHeight || 500) / 2) {
        if (!view) return;
        const zoom = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, view.zoom * factor));
        const k = zoom / view.zoom;
        view = { zoom, x: cx - (cx - view.x) * k, y: cy - (cy - view.y) * k };
        applyView();
    }
    function readableHeight() {
        const vpRect = viewport.getBoundingClientRect();
        const elRect = el.getBoundingClientRect();
        const dockHeight = Math.max(...[...el.querySelectorAll('.erd-dock')].map((dock) =>
            dock.offsetHeight + (parseFloat(getComputedStyle(dock).bottom) || 0)), 0);
        let avail = Math.max(1, viewport.clientHeight - dockHeight - 12);
        if (elRect.height > 0 && vpRect.height > elRect.height + 4) {
            avail = Math.min(avail, Math.max(1, elRect.height - dockHeight - 12));
        }
        for (const dock of el.querySelectorAll('.erd-dock')) {
            const dr = dock.getBoundingClientRect();
            if (dr.height > 0 && dr.top > vpRect.top + 40) {
                avail = Math.min(avail, dr.top - vpRect.top - 12);
            }
        }
        return Math.max(1, avail);
    }
    // Strip boards: keep the row of frames vertically centered and horizontally reachable.
    function clampStrip(x, y) {
        const b = contentBounds(), margin = 16;
        const clamp = (pos, start, size, avail) => {
            const high = margin - start * view.zoom, low = avail - (start + size) * view.zoom - margin;
            return low > high ? (low + high) / 2 : Math.min(high, Math.max(low, pos));
        };
        const vh = readableHeight();
        const nextY = b.h * view.zoom <= vh - 40 ? stripCenterY(view.zoom, b) : clamp(y, b.y, b.h, vh);
        return [clamp(x, b.x, b.w, viewport.clientWidth), nextY];
    }
    function panTo(x, y) {
        if (layout.strip) [x, y] = clampStrip(x, y);
        else if (layout.large) {
            const height = readableHeight();
            const margin = 16;
            const clamp = (position, extent, available) => {
                const trailing = available - extent - margin;
                return Math.max(Math.min(margin, trailing), Math.min(Math.max(margin, trailing), position));
            };
            const mapHeight = lastCardBottom * view.zoom;
            y = clamp(y, mapHeight, height);
            const atBottom = mapHeight > height - margin * 2 && y === height - mapHeight - margin;
            const lastRow = orderedNodes.at(-1)?.y;
            // A short lane at the bottom may have far fewer columns than the one above.
            const rowWidth = orderedNodes.reduce((right, node) => {
                const top = node.y * view.zoom + y;
                if (atBottom && node.y !== lastRow) return right;
                if (top >= height || top + node.h * view.zoom <= 0) return right;
                return Math.max(right, (node.x + node.w) * view.zoom);
            }, 0);
            x = clamp(x, rowWidth || layout.width * view.zoom, viewport.clientWidth);
        }
        if (x === view.x && y === view.y) return;
        fitted = null;
        view = { ...view, x, y };
        applyView();
    }
    // 100% is the default zoom. Keep the point under the viewport centre fixed.
    function resetZoom() {
        if (!view) view = { zoom: 1, x: 0, y: 0 };
        const cx = (viewport.clientWidth || 800) / 2, cy = (viewport.clientHeight || 500) / 2;
        const k = 1 / view.zoom;
        const nextY = layout.strip ? stripCenterY(1, contentBounds()) : cy - (cy - view.y) * k;
        view = { zoom: 1, x: cx - (cx - view.x) * k, y: nextY };
        fitted = null;
        applyView();
    }
    function sizeToWindow() {
        if (!el.isConnected) return;
        const top = viewport.getBoundingClientRect().top;
        placeEdgeLabels();
        const height = Math.max(240, Math.round(availableBottom(el) - Math.max(0, top) - 16));
        if (viewport.style.height !== `${height}px`) viewport.style.height = `${height}px`;
    }
    let frame = 0;
    const onResize = () => { cancelAnimationFrame(frame); frame = requestAnimationFrame(() => { const refit = fitted && fitted === view; sizeToWindow(); if (refit) fit(); }); };
    const resizeObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(onResize) : null;
    resizeObserver?.observe(el);
    window.addEventListener('resize', onResize);

    // ---- selection + panel -----------------------------------------------------------
    function selectEdge(edge) {
        selectedEdge = edge || null;
        if (selectedEdge) {
            selectedKey = null;
            byKeyEl.forEach((node) => node.classList.remove('selected'));
            opts.onSelect?.(null);
        }
        lines.classList.toggle('has-selected-page', Boolean(selectedKey || selectedEdge));
        edges.forEach((elEdge) => {
            const match = Boolean(selectedEdge && elEdge.dataset.from === selectedEdge.from && elEdge.dataset.to === selectedEdge.to);
            elEdge.classList.toggle('selected', match);
            elEdge.classList.toggle('related', match || Boolean(selectedKey && (elEdge.dataset.from === selectedKey || elEdge.dataset.to === selectedKey)));
        });
        if (!selectedEdge) {
            if (!selectedKey) { panel.hidden = true; panel.innerHTML = ''; }
            drawMinimap();
            return;
        }
        const fromNode = model.byKey.get(selectedEdge.from);
        const toNode = model.byKey.get(selectedEdge.to);
        const canEdit = Boolean(opts.onEdgeUpdate && fromNode?.screenId && toNode?.screenId);
        const isCustom = Boolean(fromNode?.links && Object.prototype.hasOwnProperty.call(fromNode.links, toNode?.screenId || ''));
        panel.hidden = false;
        panel.dataset.mode = 'edge';
        panel.innerHTML = `<button type="button" class="erd-callout-close iface-panel-close" aria-label="Close link details" title="Close (Esc)">${icon('M4.5 4.5l7 7M11.5 4.5l-7 7')}</button>
            <div class="iface-edge-panel">
                <span class="iface-panel-kicker">Connection</span>
                <h4>${esc(fromNode?.label || selectedEdge.from)} &rarr; ${esc(toNode?.label || selectedEdge.to)}</h4>
                <div class="iface-edge-jumps">
                    ${fromNode ? `<button type="button" class="iface-chip-btn" data-edge-jump="${esc(fromNode.key)}">From: ${esc(fromNode.label)}</button>` : ''}
                    ${toNode ? `<button type="button" class="iface-chip-btn" data-edge-jump="${esc(toNode.key)}">To: ${esc(toNode.label)}</button>` : ''}
                </div>
                ${canEdit ? `<form class="iface-edge-form" data-edge-form>
                    <label>Transition label
                        <input type="text" name="label" maxlength="80" placeholder="e.g. Submit form, Click Login" value="${esc(selectedEdge.label || '')}" autocomplete="off">
                    </label>
                    <div class="iface-edge-actions">
                        <button type="submit" class="header-button primary">Save label</button>
                        ${isCustom && opts.onEdgeDelete ? `<button type="button" class="header-button danger" data-edge-delete>Remove link</button>` : ''}
                    </div>
                    ${!isCustom ? `<p class="iface-edge-hint">Auto-detected from page routes. Saving a label adds an explicit flow annotation.</p>` : ''}
                </form>` : `<p class="iface-edge-hint">Read-only route link.</p>`}
            </div>`;
        panel.querySelector('.iface-panel-close').onclick = () => selectEdge(null);
        panel.querySelectorAll('[data-edge-jump]').forEach((btn) => {
            btn.onclick = () => {
                const k = btn.dataset.edgeJump;
                select(k);
                reveal(k, { readable: true });
            };
        });
        panel.querySelector('[data-edge-form]')?.addEventListener('submit', async (ev) => {
            ev.preventDefault();
            const val = ev.currentTarget.elements.label.value.trim();
            const submit = ev.currentTarget.querySelector('[type="submit"]');
            if (submit) submit.disabled = true;
            try { await opts.onEdgeUpdate?.(fromNode, toNode, val); }
            finally { if (submit) submit.disabled = false; }
        });
        panel.querySelector('[data-edge-delete]')?.addEventListener('click', async (ev) => {
            ev.currentTarget.disabled = true;
            try { await opts.onEdgeDelete?.(fromNode, toNode); }
            finally { ev.currentTarget.disabled = false; }
        });
        drawMinimap();
    }

    function select(key, { focus = false } = {}) {
        selectedEdge = null;
        selectedKey = key && model.byKey.has(key) ? key : null;
        byKeyEl.forEach((node, k) => node.classList.toggle('selected', k === selectedKey));
        lines.classList.toggle('has-selected-page', Boolean(selectedKey));
        edges.forEach(edge => {
            edge.classList.remove('selected');
            edge.classList.toggle('related', edge.dataset.from === selectedKey || edge.dataset.to === selectedKey);
        });
        const node = selectedKey ? model.byKey.get(selectedKey) : null;
        panel.hidden = !node;
        panel.dataset.mode = node ? 'edit' : '';
        if (node) {
            setActivePage(node.key);
            panel.innerHTML = `<button type="button" class="erd-callout-close iface-panel-close" aria-label="Close page details" title="Close (Esc)">${icon('M4.5 4.5l7 7M11.5 4.5l-7 7')}</button>${opts.panelHtml ? opts.panelHtml(node) : `<h4>${esc(node.label)}</h4>`}`;
            panel.querySelector('.iface-panel-close').onclick = () => { select(null); byKeyEl.get(node.key)?.focus({ preventScroll: true }); };
            opts.onPanel?.(panel, node);
            if (focus) panel.querySelector('button:not(.iface-panel-close)')?.focus({ preventScroll: true });
        } else panel.innerHTML = '';
        drawMinimap();
        opts.onSelect?.(node);
    }
    function reveal(key, { readable = false } = {}) {
        const n = model.byKey.get(key);
        if (!n || !view) return;
        let vw = viewport.clientWidth;
        if (readable && key === selectedKey && !panel.hidden && getComputedStyle(panel).position === 'absolute') {
            const unobstructed = panel.getBoundingClientRect().left - viewport.getBoundingClientRect().left - 12;
            if (unobstructed >= n.w) vw = unobstructed;
        }
        const vh = readableHeight();
        // Fit remains an overview. Keyboard navigation makes the focused page
        // readable, while preserving a user's deliberate magnification above 100%.
        const zoom = readable ? Math.max(1, view.zoom) : view.zoom;
        const sx = n.x * zoom + view.x, sy = n.y * zoom + view.y;
        if (zoom !== view.zoom || sx < 0 || sy < 0 || sx + n.w * zoom > vw || sy + n.h * zoom > vh) {
            view = { zoom, x: vw / 2 - (n.x + n.w / 2) * zoom, y: vh / 2 - (n.y + n.h / 2) * zoom };
            fitted = null;
            applyView();
        }
    }

    function placeCard(node) {
        const card = byKeyEl.get(node.key);
        if (card) card.style.transform = `translate(${node.x}px, ${node.y}px)`;
    }
    function neighborsOf(key) {
        const found = [];
        for (const edge of model.edges) {
            if (edge.chrome) continue;
            if (edge.from === key) found.push(edge.to);
            else if (edge.to === key) found.push(edge.from);
        }
        return found.map((id) => model.byKey.get(id)).filter(Boolean);
    }
    function applyDrag(g, clientX, clientY) {
        const node = model.byKey.get(g.node);
        if (!node) return;
        node.x = g.nodeOrigin[0] + (clientX - g.start[0]) / view.zoom;
        node.y = g.nodeOrigin[1] + (clientY - g.start[1]) / view.zoom;
        placeCard(node);
        const rest = NODE.w + NODE.gapX + NODE.linkGap;
        for (const other of g.springs || []) {
            const restPos = g.rest.get(other.key);
            if (!restPos) continue;
            const cx = node.x + node.w / 2, cy = node.y + node.h / 2;
            const ox = restPos[0] + other.w / 2, oy = restPos[1] + other.h / 2;
            const dx = ox - cx, dy = oy - cy;
            const dist = Math.hypot(dx, dy) || 1;
            const shift = (dist - rest) * 0.18;
            other.x = restPos[0] + (dx / dist) * shift;
            other.y = restPos[1] + (dy / dist) * shift;
            placeCard(other);
        }
        edges = drawEdges();
        markRelated();
        drawMinimap();
    }
    function markRelated() {
        lines.classList.toggle('has-selected-page', Boolean(selectedKey));
        edges.forEach((edge) => edge.classList.toggle('related',
            Boolean(selectedKey) && (edge.dataset.from === selectedKey || edge.dataset.to === selectedKey)));
    }
    function relayoutPinned() {
        layout = layoutIface(model, { aspect: opts.aspect || 1.6, pinned: pins, strip: stripMode });
        for (const lane of lanesEl.querySelectorAll('.iface-lane')) {
            const row = layout.lanes.find((item) => item.id === lane.dataset.lane);
            if (!row) continue;
            lane.style.transform = `translate(${row.x}px, ${row.y - 4}px)`;
            lane.style.width = `${row.w}px`;
            lane.style.height = `${row.h}px`;
        }
        for (const node of model.nodes) placeCard(node);
        edges = drawEdges();
        markRelated();
        drawMinimap();
    }

    // ---- storyboard frame cards: reorder (strip boards only) ------------------------------------------------
    let quietFocus = false;
    const refreshFrameCard = (n) => {
        const card = byKeyEl.get(n.key);
        if (!card) return;
        card.setAttribute('aria-label', frameLabel(n));
        card.title = frameLabel(n);
    };
    const refreshAllFrameCards = () => { for (const n of model.nodes) if (isFrame(n)) refreshFrameCard(n); };
    // Drag a frame along the strip: it follows the pointer sideways and a line shows where it will land.
    const dropLine = document.createElement('div');
    dropLine.className = 'iface-drop-line';
    dropLine.hidden = true;
    if (stripMode) nodesEl.append(dropLine);
    function dragFrame(g, clientX) {
        const n = model.byKey.get(g.node);
        if (!n) return;
        n.x = g.nodeOrigin[0] + (clientX - g.start[0]) / view.zoom;
        placeCard(n);
        const others = orderedNodes.filter((o) => o !== n);
        const center = n.x + n.w / 2;
        g.slot = others.filter((o) => o.x + o.w / 2 < center).length;
        const left = others[g.slot - 1], right = others[g.slot];
        const lineX = left ? left.x + left.w + NODE.gapX / 2 : (right ? right.x - NODE.gapX / 2 : 0);
        dropLine.style.transform = `translate(${lineX - 2}px, ${n.y - 6}px)`;
        dropLine.style.height = `${n.h + 12}px`;
        dropLine.hidden = false;
    }
    function applyOrder(keys) {
        if (keys) keys.forEach((key, i) => { const n = model.byKey.get(key); if (n) n.manualOrder = i; });
        relayoutPinned();
        orderedNodes = sequence();
        for (const n of orderedNodes) { const card = byKeyEl.get(n.key); if (card) nodesEl.insertBefore(card, dropLine); }
        refreshAllFrameCards();
        fitted = null;
        updateStripArrows();
    }
    async function finishReorder(g) {
        dropLine.hidden = true;
        const n = model.byKey.get(g.node);
        byKeyEl.get(g.node)?.classList.remove('iface-dragging');
        if (!n) return;
        const before = orderedNodes.map((o) => o.key);
        const others = before.filter((key) => key !== n.key);
        const slot = Math.max(0, Math.min(g.slot ?? before.indexOf(n.key), others.length));
        const after = [...others.slice(0, slot), n.key, ...others.slice(slot)];
        if (after.join('|') === before.join('|')) { placeCard(n); return; }
        const previous = new Map(model.nodes.map((o) => [o.key, o.manualOrder]));
        applyOrder(after);
        try { await opts.onReorder(after); }
        catch {
            for (const o of model.nodes) o.manualOrder = previous.get(o.key) ?? null;
            applyOrder(null);
        }
    }

    // ---- pointer: drag a card to move it, drag empty canvas to pan, click selects, double-click opens
    let gesture = null, raf = 0, clickTimer = 0, wire = null, wireKey = null, connecting = false;
    const draftWire = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    draftWire.classList.add('iface-wire-draft');
    draftWire.innerHTML = '<path/>';
    stage.append(draftWire);
    function curve(x1, y1, x2, y2, horizontal = true) {
        const bend = Math.max(28, Math.abs(horizontal ? x2 - x1 : y2 - y1) * 0.45);
        const direction = Math.sign(horizontal ? x2 - x1 : y2 - y1) || 1;
        const dx = horizontal ? bend * direction : 0, dy = horizontal ? 0 : bend * direction;
        return `M${x1},${y1} C${x1 + dx},${y1 + dy} ${x2 - dx},${y2 - dy} ${x2},${y2}`;
    }
    function markWire(key) {
        byKeyEl.get(wireKey)?.classList.remove('iface-wire-source');
        wireKey = key;
        byKeyEl.get(key)?.classList.add('iface-wire-source');
        viewport.classList.toggle('iface-wiring', Boolean(key));
        draftWire.firstElementChild.removeAttribute('d');
    }
    async function connectTo(key) {
        const from = model.byKey.get(wireKey), to = model.byKey.get(key);
        markWire(null);
        if (!from?.screenId || !to?.screenId || from === to || connecting) return;
        connecting = true;
        try { await opts.onConnect?.(from, to); }
        finally { connecting = false; }
    }
    viewport.addEventListener('click', event => {
        const source = event.target.closest('[data-wire-source]');
        if (source && event.detail === 0) markWire(source.closest('[data-node]').dataset.node);
    });
    function panGesture() {
        if (gesture?.last && !gesture.dragging) panTo(gesture.origin[0] + gesture.last[0], gesture.origin[1] + gesture.last[1]);
    }
    viewport.addEventListener('pointerdown', (e) => {
        if (e.button !== 0 || !view) return;
        clearTimeout(clickTimer);
        const edgeEl = e.target.closest('.iface-edge');
        if (edgeEl && !e.target.closest('[data-node]')) {
            e.stopPropagation();
            const idx = Number(edgeEl.dataset.edgeIndex);
            const edgeObj = Number.isInteger(idx) ? model.edges[idx] : null;
            if (edgeObj) selectEdge(edgeObj);
            return;
        }
        const node = e.target.closest('[data-node]');
        const target = node ? model.byKey.get(node.dataset.node) : null;
        if (e.target.closest('[data-wire-source]') && target) {
            e.preventDefault();
            markWire(target.key);
            wire = { id: e.pointerId, from: target, start: [e.clientX, e.clientY] };
            viewport.setPointerCapture(e.pointerId);
            return;
        }
        if (wireKey && target) { connectTo(target.key); return; }
        gesture = {
            start: [e.clientX, e.clientY], origin: [view.x, view.y], moved: false,
            node: target?.key || null, id: e.pointerId, dragging: false,
            nodeOrigin: target ? [target.x, target.y] : null,
        };
    });
    viewport.addEventListener('pointermove', (e) => {
        if (wire?.id === e.pointerId) {
            const bounds = viewport.getBoundingClientRect();
            const x = (e.clientX - bounds.left - view.x) / view.zoom;
            const y = (e.clientY - bounds.top - view.y) / view.zoom;
            draftWire.firstElementChild.setAttribute('d', curve(wire.from.x + wire.from.w, wire.from.y + wire.from.h / 2, x, y));
            return;
        }
        if (!gesture) return;
        const dx = e.clientX - gesture.start[0], dy = e.clientY - gesture.start[1];
        if (!gesture.moved && Math.hypot(dx, dy) < 4) return;
        if (!gesture.moved) {
            try { viewport.setPointerCapture(gesture.id); } catch { /* synthetic pointer */ }
            if (gesture.node) {
                gesture.dragging = true;
                const node = model.byKey.get(gesture.node);
                gesture.reorder = Boolean(opts.onReorder && layout.strip && node && isFrame(node));
                gesture.rest = new Map();
                gesture.springs = neighborsOf(gesture.node).filter((other) => !other.pinned || other.key === gesture.node);
                for (const other of gesture.springs) gesture.rest.set(other.key, [other.x, other.y]);
                if (node) {
                    const card = byKeyEl.get(node.key);
                    if (card) card.classList.add('iface-dragging');
                }
                if (gesture.reorder) gesture.springs = [];
            }
        }
        gesture.moved = true;
        gesture.last = [dx, dy];
        if (raf) return;
        raf = requestAnimationFrame(() => {
            raf = 0;
            if (gesture?.reorder) dragFrame(gesture, gesture.start[0] + gesture.last[0]);
            else if (gesture?.dragging) applyDrag(gesture, gesture.start[0] + gesture.last[0], gesture.start[1] + gesture.last[1]);
            else panGesture();
        });
    });
    const end = (event) => {
        if (wire?.id === event.pointerId) {
            const activeWire = wire;
            const key = document.elementFromPoint(event.clientX, event.clientY)?.closest('[data-node]')?.dataset.node;
            wire = null;
            if (key && key !== wireKey) {
                connectTo(key);
            } else if (!key && activeWire.from && opts.onBranch && Math.hypot(event.clientX - activeWire.start[0], event.clientY - activeWire.start[1]) >= 36) {
                const bounds = viewport.getBoundingClientRect();
                const x = Math.round((event.clientX - bounds.left - view.x) / view.zoom);
                const y = Math.round((event.clientY - bounds.top - view.y) / view.zoom);
                markWire(null);
                opts.onBranch(activeWire.from, { x, y });
            } else {
                draftWire.firstElementChild.removeAttribute('d');
            }
            return;
        }
        const g = gesture;
        if (!g || g.id !== event.pointerId) return;
        if (g.moved) g.last = [event.clientX - g.start[0], event.clientY - g.start[1]];
        if (g.reorder) dragFrame(g, event.clientX);
        else if (g.dragging) applyDrag(g, event.clientX, event.clientY);
        else panGesture();
        gesture = null;
        if (g.reorder) { finishReorder(g); return; }
        if (g.dragging) {
            const node = model.byKey.get(g.node);
            byKeyEl.get(g.node)?.classList.remove('iface-dragging');
            if (node) {
                if (g.rest) for (const other of g.springs || []) {
                    const rest = g.rest.get(other.key);
                    if (!rest || other.pinned) continue;
                    other.x = rest[0];
                    other.y = rest[1];
                }
                pins[node.screenKey || node.key] = { x: node.x, y: node.y, pinned: true };
                node.pinned = true;
                relayoutPinned();
                opts.onPin?.({ ...(pins) });
            }
            return;
        }
        if (g.moved) return;
        if (g.node) clickTimer = setTimeout(() => select(g.node), 270);
        else select(null);
    };
    viewport.addEventListener('pointerup', end);
    viewport.addEventListener('pointercancel', () => {
        if (gesture?.reorder) {
            dropLine.hidden = true;
            byKeyEl.get(gesture.node)?.classList.remove('iface-dragging');
            relayoutPinned();
        }
        gesture = null; wire = null; markWire(null);
    });
    viewport.addEventListener('dblclick', (e) => {
        const node = e.target.closest('[data-node]');
        // Storyboard frames: double-click opens the frame's details (the host's modal), not the page editor. It never
        // starts a drag (a click with no movement never does).
        if (node && opts.onOpenShot && isFrame(model.byKey.get(node.dataset.node))) {
            clearTimeout(clickTimer);
            e.preventDefault();
            opts.onOpenShot(model.byKey.get(node.dataset.node));
            return;
        }
        if (node) {
            clearTimeout(clickTimer);
            e.preventDefault();
            const entry = model.byKey.get(node.dataset.node);
            opts.onSelect?.(entry);
            opts.onOpen?.(entry, 'compare');
        }
    });
    viewport.addEventListener('wheel', (e) => {
        if (!view) return;
        e.preventDefault();
        const r = viewport.getBoundingClientRect();
        // Command+scroll zooms (up in, down out). Control and a plain scroll pan. Chrome also sets ctrlKey for Command+scroll, so the check is Meta only.
        if (e.metaKey || e.getModifierState?.('Meta')) zoomAt(Math.exp(-e.deltaY * 0.01), e.clientX - r.left, e.clientY - r.top);
        else if (layout.strip) panTo(view.x - (e.deltaX || e.deltaY), view.y);
        else panTo(view.x - e.deltaX, view.y - e.deltaY);
    }, { passive: false });
    viewport.addEventListener('focusin', (e) => {
        const node = e.target.closest?.('[data-node]');
        if (node) {
            setActivePage(node.dataset.node);
            if (!quietFocus && node.matches(':focus-visible')) reveal(node.dataset.node, { readable: true });
        }
    });
    viewport.addEventListener('keydown', (e) => {
        const node = e.target.closest?.('[data-node]');
        if (e.key === 'Escape' && wireKey) { e.preventDefault(); markWire(null); return; }
        if (e.target.closest?.('[data-wire-source]')) return;
        if (node && wireKey && e.key === 'Enter') { e.preventDefault(); connectTo(node.dataset.node); return; }
        if (node && e.key === 'Enter') { e.preventDefault(); opts.onOpen?.(model.byKey.get(node.dataset.node)); return; }
        if (node && e.key === ' ') { e.preventDefault(); select(node.dataset.node, { focus: true }); return; }
        if (node && roving) {
            const index = orderedNodes.findIndex((page) => page.key === node.dataset.node);
            const next = {
                ArrowLeft: index - 1, ArrowUp: index - 1,
                ArrowRight: index + 1, ArrowDown: index + 1,
                ...(layout.strip ? {} : { Home: 0, End: orderedNodes.length - 1 }),
            }[e.key];
            if (next !== undefined) {
                e.preventDefault();
                const page = orderedNodes[Math.max(0, Math.min(next, orderedNodes.length - 1))];
                byKeyEl.get(page.key).focus({ preventScroll: true });
                return;
            }
        }
        const step = e.shiftKey ? 160 : 60;
        const pan = { ArrowLeft: [step, 0], ArrowRight: [-step, 0], ArrowUp: [0, step], ArrowDown: [0, -step] }[e.key];
        if (pan && !node && view) { e.preventDefault(); panTo(view.x + pan[0], view.y + pan[1]); return; }
        if (e.key === '+' || e.key === '=') { e.preventDefault(); zoomAt(1.2); }
        else if (e.key === '-') { e.preventDefault(); zoomAt(1 / 1.2); }
        else if (e.key === '0') { e.preventDefault(); fit(); }
    });
    el.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && (selectedKey || selectedEdge) && !e.defaultPrevented) {
            e.preventDefault();
            if (selectedEdge) { selectEdge(null); return; }
            const key = selectedKey;
            select(null);
            byKeyEl.get(key)?.focus({ preventScroll: true });
            return;
        }
        if (e.target.matches('input, select, textarea')) return;
        if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'z') { e.preventDefault(); (e.shiftKey ? opts.onRedo : opts.onUndo)?.(); }
    });

    // ---- docks ------------------------------------------------------------------------
    const act = {
        'add-page': () => opts.onAddPage?.($('[data-iface="add-page"]')),
        'add-assets': () => opts.onAddAssets?.(),
        'add-endpoint': () => opts.onAddEndpoint?.($('[data-iface="add-endpoint"]')),
        undo: () => opts.onUndo?.(), redo: () => opts.onRedo?.(),
        'zoom-in': () => zoomAt(1.2), 'zoom-out': () => zoomAt(1 / 1.2), 'reset-zoom': () => resetZoom(), fit: () => fit(),
        tidy: () => {
            for (const k of Object.keys(pins)) delete pins[k];
            for (const n of model.nodes) { n.pinned = false; byKeyEl.get(n.key)?.classList.remove('iface-pinned'); }
            relayoutPinned();
            fit();
            opts.onPin?.({});
            opts.onTidy?.();
        },
    };
    el.querySelectorAll('[data-iface]').forEach((b) => b.addEventListener('click', () => act[b.dataset.iface]?.()));
    el.querySelectorAll('[data-strip]').forEach((b) => b.addEventListener('click', () => {
        if (view) panTo(view.x - Number(b.dataset.strip) * (viewport.clientWidth || 800) * 0.8, view.y);
    }));
    const setHistory = (canUndo, canRedo) => { $('[data-iface="undo"]').disabled = !canUndo; $('[data-iface="redo"]').disabled = !canRedo; };
    setHistory(Boolean(opts.canUndo), Boolean(opts.canRedo));
    if (!opts.onAddPage) $('[data-iface="add-page"]').disabled = true;
    if (!opts.onAddAssets) $('[data-iface="add-assets"]').hidden = true;
    if (!opts.onAddEndpoint) $('[data-iface="add-endpoint"]').hidden = true;

    function setShot(key, shot) {
        const node = model.byKey.get(key);
        if (!node || node.lane === 'ajax' || node.lane === 'guidance' || node.kind === 'endpoint') return;
        node.shot = { ...(node.shot || {}), ...shot };
        const card = byKeyEl.get(key);
        if (!card) return;
        const shotFrameSrc = isShotNode(node) ? (shot?.thumb || shot?.image || '') : '';
        if (shotFrameSrc) {
            const existing = card.querySelector('img.iface-shot-frame');
            if (existing && (existing.getAttribute('src') === shotFrameSrc || existing.dataset.shotSrc === shotFrameSrc)) {
                existing.classList.add('iface-shot-current');
                return;
            }
            const img = document.createElement('img');
            img.className = 'iface-shot iface-shot-frame iface-shot-current';
            img.alt = '';
            img.draggable = false;
            img.decoding = 'async';
            img.loading = 'eager';
            img.dataset.shotSrc = shotFrameSrc;
            img.src = shotFrameSrc;
            if (shot?.captured_at) img.title = `Shot frame ${shot.captured_at}`;
            const slot = card.querySelector('.iface-shot, .iface-mini-stencil, .iface-card-content');
            if (slot) slot.replaceWith(img);
            else card.querySelector('.iface-node-head')?.insertAdjacentElement('afterend', img);
            return;
        }
        if (shot?.stencil) {
            const existing = card.querySelector('img.iface-stencil-thumb');
            if (existing && (existing.getAttribute('src') === shot.stencil || existing.dataset.shotSrc === shot.stencil)) {
                if (shot.current !== false) existing.classList.add('iface-shot-current');
                if (shot.captured_at) existing.title = `Stencil captured ${shot.captured_at}`;
                return;
            }
            const img = document.createElement('img');
            img.className = 'iface-shot iface-stencil-thumb';
            img.alt = '';
            img.draggable = false;
            img.decoding = 'async';
            img.loading = 'eager';
            img.dataset.shotSrc = shot.stencil;
            img.src = shot.stencil;
            if (shot.captured_at) img.title = `Stencil captured ${shot.captured_at}`;
            const slot = card.querySelector('.iface-shot, .iface-mini-stencil, .iface-card-content');
            if (slot) slot.replaceWith(img);
            else card.querySelector('.iface-node-head')?.insertAdjacentElement('afterend', img);
            return;
        }
        return;
        if (false && shot?.image) {
            img.dataset.shotSrc = shot.image;
            img.src = shot.image;
            if (shot.current !== false) img.classList.add('iface-shot-current');
            if (shot.captured_at) img.title = `Captured ${shot.captured_at}`;
            const slot = card.querySelector('.iface-shot');
            if (slot) slot.replaceWith(img);
            else card.querySelector('.iface-node-head')?.insertAdjacentElement('afterend', img);
        } else if (shot?.reason) {
            const missing = card.querySelector('.iface-shot-missing');
            if (missing) missing.title = shot.reason;
        }
    }

    function setPageCount(text, title) {
        const count = $('[data-iface="page-count"]');
        const divider = $('[data-iface="count-divider"]');
        if (!count) return;
        const label = String(text || '');
        count.textContent = label;
        count.title = title || label;
        count.hidden = !label;
        if (divider) divider.hidden = !label;
    }

    function setAdvanced(node) {
        const slot = $('[data-iface="advanced-slot"]');
        if (!slot) return;
        slot.replaceChildren();
        if (node) slot.append(node);
    }

    return {
        el, dock, get layout() { return layout; }, fit, zoomAt, resetZoom, reveal, select, setHistory, setShot, setPageCount, setAdvanced, canFilterLinks, setAllLinks,
        get view() { return view; },
        get selectedKey() { return selectedKey; },
        mounted() {
            sizeToWindow();
            if (view) applyView(); else initialView();
            if (selectedKey) select(selectedKey);
            const focusNode = opts.focusKey && byKeyEl.get(opts.focusKey);
            if (focusNode) { setActivePage(opts.focusKey); quietFocus = true; focusNode.focus({ preventScroll: true }); quietFocus = false; }
        },
        destroy() { resizeObserver?.disconnect(); window.removeEventListener('resize', onResize); cancelAnimationFrame(frame); cancelAnimationFrame(raf); clearTimeout(clickTimer); el.remove(); },
    };
}
