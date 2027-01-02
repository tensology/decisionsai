// Planning board. The host supplies the graph and persists edits and viewport state.
import { SHAPE_KIND, layoutIface, storyboardOrder, NODE, NOTE, cleanNotes, noteDropTarget } from './iface-model.js?v=20270112-pencil1';
import { shapeGlyph } from './flow-nodes.js?v=20261212-still-fades';
import { esc, availableBottom, openDrawer } from './canvas-chrome.js?v=20261103-ifaces3';
import { Bound } from './canvas-gfx/bound.js?v=20261213-affine-canvas';
import {
    computeBestPorts,
    generateCurvePath,
    generateOrthogonalPath,
    longestSegmentMidpoint,
    pointsToRoundedSvgPath,
    resolveConnectorDragPoint,
} from './canvas-gfx/connector-router.js?v=20261213-affine-canvas';
import { SpatialGrid, createRafCoalescer } from './canvas-gfx/spatial-grid.js?v=20261213-affine-canvas';
import { AdaptiveStrideController, SnapEngine, alignItems, distributeItems } from './canvas-gfx/snap-engine.js?v=20261213-affine-canvas';
import { FRAME_COLORS } from './flow-meta.js?v=20261214-cutroom3';
import { findSpatialNeighbor } from './sitemap-tree-layout.js?v=20261213-affine-p2';

const MIN_ZOOM = 0.05, MAX_ZOOM = 2;
const STAR_PATH = 'M8 1.8l1.9 3.9 4.3.6-3.1 3 .7 4.3L8 11.6l-3.8 2 .7-4.3-3.1-3 4.3-.6z';
const icon = (d) => `<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false"><path d="${d}" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

// Flow arrows are labelled by type. Site-wide menu links (chrome, or "nav" links from the flow map) stay hidden
// until the show-all toggle is on, so the default view is readable.
export const FLOW_LABELS_PUBLIC = { navigation: 'navigation', form: 'form submit', redirect: 'redirect', auth: 'auth gate', success: 'success', failure: 'failure' };
export const FLOW_TYPES = ['navigation', 'form', 'redirect', 'auth', 'success', 'failure'];
export function classifyFlowEdge(e) {
    if (!e || e.kind === 'parent' || e.kind === 'sequence' || e.derived) return '';
    const kind = String(e.kind || '').toLowerCase();
    const label = String(e.label || '').trim();
    if (kind === 'auth' || kind === 'gate' || /\bauth\b/i.test(label) || /sign-in required|authentication boundary/i.test(label)) return 'auth';
    if (kind === 'success' || /^success\b/i.test(label)) return 'success';
    if (kind === 'failure' || kind === 'error' || /^(failure|error)\b/i.test(label)) return 'failure';
    if (kind === 'redirect' || /^redirect\b/i.test(label) || /^(HTTP\s*\d{3}|client redirect)\b/i.test(label)) return 'redirect';
    if (kind === 'form' || /^form\b/i.test(label) || /^(POST|PUT|PATCH|DELETE)\b/.test(label)) return 'form';
    return 'navigation';
}
export function flowEdgeLabel(e, flow = classifyFlowEdge(e)) {
    const label = String(e?.label || '').trim();
    if (!flow) return label;
    if (flow === 'form' && label) return label.slice(0, 40);
    if (!label) return FLOW_LABELS_PUBLIC[flow];
    if (flow === 'navigation') return label.slice(0, 40);
    return `${FLOW_LABELS_PUBLIC[flow]} · ${label}`.slice(0, 48);
}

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
    let layoutMode = opts.layoutMode || 'auto'; // 'auto' | 'lanes' | 'tree' | 'radial'
    let altitude = stripMode ? 'flows' : (opts.altitude || 'flows'); // 'overview' | 'flows'
    let edgeStyle = opts.edgeStyle || 'auto';   // 'auto' | 'orthogonal' | 'curved'
    let marqueeMode = false;
    const collapsedKeys = new Set(opts.collapsed || []);
    let frames = Array.isArray(opts.frames) ? opts.frames.map((f) => ({ ...f })) : [];
    let selectedFrameId = null;
    const notesEnabled = !stripMode && !isStoryboard && typeof opts.onNotesChange === 'function';
    let notes = notesEnabled ? cleanNotes(opts.notes) : [];
    let presentState = null; // { index, order }
    const readPref = (k, fallback = false) => { try { const v = localStorage.getItem(k); return v == null ? fallback : v === '1'; } catch { return fallback; } };
    const writePref = (k, val) => { try { localStorage.setItem(k, val ? '1' : '0'); } catch {} };
    let snapGrid = readPref('decisions.iface.snapGrid', false);
    let showGroupTabs = readPref('decisions.iface.groupTabs', true);
    let lastPointer = { x: 240, y: 180 };
    const GRID_STEP = 24;

    let layout = layoutIface(model, { aspect: opts.aspect || 1.6, pinned: pins, strip: stripMode, mode: layoutMode, altitude, collapsed: collapsedKeys });
    let view = opts.view || null;
    let selectedKey = opts.selectedKey && model.byKey.get(opts.selectedKey) ? opts.selectedKey : null;
    const selectedKeys = new Set(selectedKey ? [selectedKey] : []);
    const el = document.createElement('div');
    el.className = `erd-editor iface-canvas${stripMode ? ' iface-strip' : ''}`;
    el.dataset.altitude = altitude;
    el.innerHTML = `<div class="erd-body">
        <div class="erd-viewport iface-viewport" tabindex="0" role="application" aria-label="${isStoryboard ? 'Storyboard' : 'Interfaces'} canvas: arrow keys pan, plus and minus zoom, Tab to the ${itemNoun}s${layout.large ? ', then use arrow keys to browse' : ''}">
            <div class="erd-stage"><div class="iface-frames" aria-label="${isStoryboard ? 'Scenes' : 'Journey frames'}"></div><svg class="erd-lines iface-lines" aria-hidden="true"></svg><div class="iface-lanes"></div><div class="erd-nodes iface-nodes" role="list" aria-label="${isStoryboard ? 'Shots' : 'Pages'}"></div><div class="iface-notes" aria-label="Sticky notes"></div><svg class="iface-guides" aria-hidden="true"></svg><div class="iface-ghost-layer" aria-hidden="true"></div><div class="iface-marquee" hidden aria-hidden="true"></div></div>
        </div>
        ${stripMode ? `<button type="button" class="iface-strip-arrow iface-strip-prev" data-strip="-1" aria-label="Scroll frames left" title="Scroll frames left" hidden>${icon('M10 3 5 8l5 5')}</button><button type="button" class="iface-strip-arrow iface-strip-next" data-strip="1" aria-label="Scroll frames right" title="Scroll frames right" hidden>${icon('M6 3l5 5-5 5')}</button>` : ''}
        <div class="iface-multi-bar" role="toolbar" aria-label="Multi-selection actions" hidden>
            <span class="iface-multi-count" data-multi-count></span>
            <span class="erd-dock-divider" aria-hidden="true"></span>
            <button type="button" class="erd-dock-button" data-multi-align="left" title="Align left edges" aria-label="Align left">${icon('M3 2v12M5 4h8v3H5zM5 9h5v3H5z')}</button>
            <button type="button" class="erd-dock-button" data-multi-align="center" title="Align horizontal centers" aria-label="Align center">${icon('M8 2v12M4 4h8v3H4zM5.5 9h5v3h-5z')}</button>
            <button type="button" class="erd-dock-button" data-multi-align="right" title="Align right edges" aria-label="Align right">${icon('M13 2v12M3 4h8v3H3zM6 9h5v3H6z')}</button>
            <button type="button" class="erd-dock-button" data-multi-align="top" title="Align top edges" aria-label="Align top">${icon('M2 3h12M4 5v8h3V5zM9 5v5h3V5z')}</button>
            <button type="button" class="erd-dock-button" data-multi-align="middle" title="Align vertical centers" aria-label="Align middle">${icon('M2 8h12M4 4v8h3V4zM9 5.5v5h3v-5z')}</button>
            <button type="button" class="erd-dock-button" data-multi-align="bottom" title="Align bottom edges" aria-label="Align bottom">${icon('M2 13h12M4 3v8h3V3zM9 6v5h3V6z')}</button>
            <span class="erd-dock-divider" aria-hidden="true"></span>
            <button type="button" class="erd-dock-button erd-dock-wide" data-multi-dist="h" title="Distribute horizontally" aria-label="Distribute horizontally" hidden><span class="erd-dock-label">Dist H</span></button>
            <button type="button" class="erd-dock-button erd-dock-wide" data-multi-dist="v" title="Distribute vertically" aria-label="Distribute vertically" hidden><span class="erd-dock-label">Dist V</span></button>
            ${opts.onFramesChange ? `<button type="button" class="erd-dock-button erd-dock-wide" data-multi-frame title="Wrap selected cards in a frame (F)">${icon('M2.5 3.5h11v9h-11zM2.5 6h11')}<span class="erd-dock-label">Frame</span></button>` : ''}
        </div>
        <div class="iface-present-bar" role="toolbar" aria-label="Walkthrough controls" hidden>
            <button type="button" class="erd-dock-button" data-present="prev" aria-label="Previous frame" title="Previous (Left arrow)">${icon('M10 3 5 8l5 5')}</button>
            <span class="iface-present-label" data-present-label></span>
            <button type="button" class="erd-dock-button" data-present="next" aria-label="Next frame" title="Next (Right arrow)">${icon('M6 3l5 5-5 5')}</button>
            ${isStoryboard && opts.onPresentPlayScene ? `<button type="button" class="erd-dock-button erd-dock-wide" data-present="play-scene" aria-label="Play shots in this scene" title="Play shots in this scene"><span class="erd-dock-label erd-dock-label-keep">Play scene</span></button>` : ''}
            <span class="erd-dock-divider" aria-hidden="true"></span>
            <button type="button" class="erd-dock-button erd-dock-wide" data-present="exit" aria-label="Exit walkthrough" title="Exit (Esc)"><span class="erd-dock-label">Exit</span></button>
        </div>
        <div class="erd-dock erd-dock-left iface-dock" role="toolbar" aria-label="Edit ${itemNoun}s">
            <span data-iface="finder-slot"></span>
            <button type="button" class="erd-dock-button erd-dock-wide" data-iface="add-page" aria-label="Add ${itemNoun}" title="Add ${itemNoun}">${icon('M8 3v10M3 8h10')}<span class="erd-dock-label">Add ${itemNoun}</span></button>
            ${stripMode ? '' : `<button type="button" class="erd-dock-button" data-iface="add-assets" aria-label="Attach project files" title="Attach project files">${icon('M8 10V2m-3 3 3-3 3 3M3 10v4h10v-4')}</button>
            <button type="button" class="erd-dock-button" data-iface="add-endpoint" aria-label="Add endpoint" title="Add endpoint"${isStoryboard ? ' hidden' : ''}>${icon('M5.5 4 2 8l3.5 4m5-8L14 8l-3.5 4M9 3 7 13')}</button>`}
            ${stripMode ? '' : `<span class="erd-dock-divider" aria-hidden="true"></span>
            <div class="iface-mode-seg iface-altitude-seg" role="group" aria-label="Canvas altitude">
                <button type="button" data-altitude="overview" aria-pressed="${altitude === 'overview'}" title="Overview by auth zone and journey">Overview</button>
                <button type="button" data-altitude="flows" aria-pressed="${altitude === 'flows'}" title="Detailed page flows">Flows</button>
            </div>
            <button type="button" class="erd-dock-button" data-iface="select-mode" aria-label="Box select mode (or Shift+drag)" title="Box select mode (or hold Shift + drag)" aria-pressed="false">${icon('M3 3h3M10 3h3M3 13h3M10 13h3M3 6v4M13 6v4')}</button>
            <div class="iface-mode-seg" role="group" aria-label="Layout mode">
                <button type="button" data-layout-mode="auto" aria-pressed="${layoutMode === 'auto'}" title="Automatic layout">Auto</button>
                <button type="button" data-layout-mode="lanes" aria-pressed="${layoutMode === 'lanes'}" title="Swimlane bands">Lanes</button>
                <button type="button" data-layout-mode="tree" aria-pressed="${layoutMode === 'tree'}" title="Hierarchical tree">Tree</button>
                <button type="button" data-layout-mode="radial" aria-pressed="${layoutMode === 'radial'}" title="Hub radial">Radial</button>
            </div>
            <button type="button" class="erd-dock-button erd-dock-wide" data-iface="edge-style" aria-label="Connector routing style" title="Switch connector routing (Auto / Orthogonal / Curved)">${icon('M3 12h4V4h6')}<span class="erd-dock-label erd-dock-label-keep" data-edge-style-label>Auto</span></button>`}
            ${opts.onFramesChange ? `<button type="button" class="erd-dock-button erd-dock-wide" data-iface="add-frame" aria-label="Add ${isStoryboard ? 'scene' : 'journey'} frame" title="Group selected or add ${isStoryboard ? 'scene' : 'journey'} frame (F)">${icon('M2.5 3.5h11v9h-11zM2.5 6h11')}<span class="erd-dock-label">${isStoryboard ? 'Scene' : 'Frame'}</span></button>` : ''}
            <span class="erd-dock-divider" aria-hidden="true"></span>
            <button type="button" class="erd-dock-button" data-iface="undo" aria-label="Undo" title="Undo (⌘Z)">${icon('M6 4 3 7l3 3M3.5 7H10a3 3 0 0 1 0 6H8')}</button>
            <button type="button" class="erd-dock-button" data-iface="redo" aria-label="Redo" title="Redo (⇧⌘Z)">${icon('M10 4l3 3-3 3M12.5 7H6a3 3 0 0 0 0 6h2')}</button>
            ${stripMode ? '' : `<button type="button" class="erd-dock-button" data-iface="export-png" aria-label="Export full sitemap PNG" title="Export full sitemap as PNG">${icon('M8 2.5v8M5 7.5l3 3 3-3M3 12.5h10')}</button>`}
            <span data-iface="advanced-slot"></span>
            ${stripMode ? '' : `<button type="button" class="erd-dock-button erd-dock-wide iface-orphans-btn" data-iface="orphans" aria-haspopup="dialog" title="Inspect, restore, or prune stale and orphan screens"${(model.orphans || []).length ? '' : ' hidden'}><span class="iface-orphan-dot" aria-hidden="true"></span><span class="erd-dock-label erd-dock-label-keep" data-orphans-label>${(model.orphans || []).length} stale/orphan</span></button>`}
            ${notesEnabled ? `<button type="button" class="erd-dock-button erd-dock-wide" data-iface="add-note" aria-label="Add sticky note" title="Add a sticky note">${icon('M3 3h10v10H3zM6 3v10')}<span class="erd-dock-label">Note</span></button>` : ''}
            <span class="erd-dock-divider" data-iface="count-divider" hidden aria-hidden="true"></span>
            <span class="iface-map-status" data-iface="page-count" hidden></span>
        </div>
        <div class="erd-dock erd-dock-right" role="toolbar" aria-label="Zoom">
            <button type="button" class="erd-dock-button erd-dock-wide" data-iface="present" aria-label="Walkthrough presentation mode" title="Walkthrough frames" ${frames.length ? '' : 'hidden'}><span class="erd-dock-label erd-dock-label-keep">Present</span></button>
            <button type="button" class="erd-dock-button erd-zoom-100" data-iface="reset-zoom" aria-label="Reset zoom" title="Reset zoom to 100%"><svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true" focusable="false"><circle cx="6.5" cy="6.5" r="4.1" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M9.7 9.7 13 13" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/><text x="6.5" y="7.7" text-anchor="middle" font-size="3.2" font-weight="700" fill="currentColor" stroke="none">100</text></svg></button>
            <button type="button" class="erd-dock-button" data-iface="zoom-out" aria-label="Zoom out" title="Zoom out">${icon('M3.5 8h9')}</button>
            <output class="erd-zoom" aria-live="polite" title="Zoom level">100%</output>
            <button type="button" class="erd-dock-button" data-iface="zoom-in" aria-label="Zoom in" title="Zoom in">${icon('M8 3.5v9M3.5 8h9')}</button>
            <span class="erd-dock-divider" aria-hidden="true"></span>
            <button type="button" class="erd-dock-button erd-dock-wide" data-iface="fit" aria-label="Fit to view" title="Fit to view"><span class="erd-dock-label erd-dock-label-keep">Fit</span></button>
            ${stripMode ? '' : `<button type="button" class="erd-dock-button erd-dock-wide" data-iface="tidy" aria-label="Tidy layout" title="Reset dragged cards to organized bands">${icon('M2.5 3.5h4.5v4H2.5zM9 3.5h4.5v4H9zM2.5 9.5h4.5v4H2.5zM9 9.5h4.5v4H9z')}<span class="erd-dock-label erd-dock-label-keep">Tidy</span></button>`}
        </div>
        ${stripMode ? '' : `<nav class="iface-group-tabs" aria-label="Journey groups" hidden></nav>
        <div class="iface-mobile-branch-wrap" hidden><label class="sr-only" for="iface-branch-select">Jump to page</label><select id="iface-branch-select" class="iface-mobile-branch" aria-label="Jump to page"></select></div>
        <div class="iface-quick-add" role="menu" aria-label="Quick add" hidden></div>
        <div class="iface-minimap" aria-label="${isStoryboard ? 'Storyboard' : 'Sitemap'} minimap" title="Click or drag to pan"><canvas width="180" height="112"></canvas></div>`}
        <aside class="erd-panel iface-panel" aria-label="${isStoryboard ? 'Shot' : 'Page'} details" hidden></aside>
    </div>`;
    const $ = (s) => el.querySelector(s);
    const viewport = $('.erd-viewport'), stage = $('.erd-stage'), nodesEl = $('.iface-nodes'), lanesEl = $('.iface-lanes'), lines = $('.iface-lines'), panel = $('.iface-panel');
    const framesEl = $('.iface-frames'), guidesEl = $('.iface-guides'), ghostLayer = $('.iface-ghost-layer'), marqueeEl = $('.iface-marquee');
    const notesEl = $('.iface-notes');
    const multiBar = $('.iface-multi-bar'), presentBar = $('.iface-present-bar');
    const groupTabsEl = $('.iface-group-tabs');
    const quickAddEl = $('.iface-quick-add');
    const mobileBranchWrap = $('.iface-mobile-branch-wrap');
    const mobileBranchSelect = $('.iface-mobile-branch');
    const dock = $('.iface-dock');
    const minimapWrap = $('.iface-minimap');
    const minimapCanvas = minimapWrap?.querySelector('canvas');
    let selectedEdge = null;
    const spatialGrid = new SpatialGrid(600);
    const snapEngine = new SnapEngine();
    const snapStride = new AdaptiveStrideController({ heavyCostMs: 5, maxStride: 3, recoveryCostMs: 2 });
    const edgeMidpoints = new Map();

    // ---- nodes, lanes, edges ---------------------------------------------------------
    const allShotsInPublic = model.nodes.length > 0 && model.nodes.filter((n) => n.lane === 'public').every(isShotNode);
    const renderLanesHtml = () => layout.lanes.map((l) => {
        const laneLabel = (l.id === 'public' && allShotsInPublic) ? 'Storyboard Shots' : l.label;
        const hc = l.healthCounts;
        const healthDots = hc
            ? `<span class="iface-zone-health" aria-label="Zone health summary">${
                hc.live ? `<span class="iface-zone-pill" data-health="live" title="${hc.live} live">${hc.live}</span>` : ''
            }${
                hc.auth ? `<span class="iface-zone-pill" data-health="auth" title="${hc.auth} auth-gated">${hc.auth}</span>` : ''
            }${
                hc.error ? `<span class="iface-zone-pill" data-health="error" title="${hc.error} with errors">${hc.error}</span>` : ''
            }${
                hc.planned ? `<span class="iface-zone-pill" data-health="planned" title="${hc.planned} uncaptured or planned">${hc.planned}</span>` : ''
            }</span>`
            : '';
        return `<section class="iface-lane" data-lane="${esc(l.id)}" style="transform: translate(${l.x}px, ${l.y - 4}px); width: ${l.w}px; height: ${l.h}px"><h3>${esc(laneLabel)} <small>${l.count}</small>${healthDots}</h3></section>`;
    }).join('');
    lanesEl.innerHTML = renderLanesHtml();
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
        const realShotSrc = n.shot?.thumb || n.shot?.image || '';
        if (isShotNode(n) && realShotSrc) {
            return `<img class="iface-shot iface-shot-frame iface-shot-current" alt="" decoding="async" loading="lazy" draggable="false" src="${esc(realShotSrc)}"${n.shot?.captured_at ? ` title="Shot frame ${esc(n.shot.captured_at)}"` : ''}>`;
        }
        if (n.pencil?.source === 'scene' && n.pencil.src) {
            return `<img class="iface-shot iface-stencil-thumb iface-scene-preview" alt="${esc(n.label)} Pencil design" src="${esc(n.pencil.src)}" draggable="false">`;
        }
        if (n.outline?.status === 'verified') {
            if (n.outline.src && n.outline.scene)
                return `<img class="iface-shot iface-stencil-thumb" alt="Editable outline" decoding="async" loading="lazy" draggable="false" data-scene="${esc(n.outline.scene)}" src="${esc(n.outline.src)}">`;
            return '<div class="iface-mini-stencil" style="place-content:center;align-items:center;color:#405167;font:500 13px system-ui">Outline unavailable</div>';
        }
        if (realShotSrc) {
            return `<img class="iface-shot iface-shot-real iface-shot-current" alt="" decoding="async" loading="lazy" draggable="false" src="${esc(realShotSrc)}"${n.shot?.captured_at ? ` title="Captured ${esc(n.shot.captured_at)}"` : ''}>`;
        }
        if (n.pencil?.status === 'ready' && n.pencil.src) {
            return `<div class="iface-pencil-thumb"><img class="iface-shot iface-stencil-thumb iface-pencil-shot" alt="${esc(n.label)} Pencil draft" decoding="async" loading="lazy" draggable="false" src="${esc(n.pencil.src)}"><span class="iface-pencil-label">Pencil draft</span></div>`;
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
        const comment = !isFrameCard && n.note && n.kind !== 'endpoint' ? `<div class="iface-card-note" data-note-for="${esc(n.key)}"><small class="iface-note" title="${esc(n.note)}">${esc(n.note)}</small></div>` : '';
        const thumb = part || n.quiet || n.lane === 'guidance' ? '' : miniStencilHtml(n);
        const method = part && n.method ? `<span class="iface-part-method">${esc(n.method)}</span>` : '';
        const route = esc(n.route || (n.lane === 'guidance' ? 'guidance' : 'no route'));
        const endpoint = n.kind === 'endpoint';
        const kind = part ? (n.kind === 'endpoint' ? 'Endpoint' : 'Part') : (SHAPE_KIND[n.shape] || 'Page');
        const access = n.access || 'public';
        const accessOpen = access === 'public';
        // Only show a subtle padlock on login-protected pages; public pages need no mystery open circle.
        const accessMark = accessOpen ? '' : `<span class="plan-sitemap-access" data-open="false" title="Needs a login"><svg viewBox="0 0 16 16" aria-hidden="true"><rect x="3.25" y="7" width="9.5" height="6.25" rx="1.2" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M5.5 7V5.1a2.5 2.5 0 0 1 5 0V7" fill="none" stroke="currentColor" stroke-width="1.5"/></svg></span>`;
        const health = n.health || { status: 'planned', label: 'Planned', details: 'Not captured yet' };
        const healthDot = !part && !isFrameCard && n.lane !== 'guidance'
            ? `<span class="iface-health-dot" data-health="${esc(health.status)}" title="${esc(health.details || health.label)}" aria-label="${esc(health.details || health.label)}"></span>`
            : '';
        const srcBase = n.sourceFile ? String(n.sourceFile).split('/').pop() : '';
        const srcShort = srcBase ? (n.sourceLine ? `${srcBase}:${n.sourceLine}` : srcBase) : '';
        const srcFull = n.sourceFile ? (n.sourceLine ? `${n.sourceFile}:${n.sourceLine}` : n.sourceFile) : '';
        const sourceTag = !isFrameCard && !endpoint && srcShort
            ? `<span class="iface-source-file" title="${esc(srcFull)}">${esc(srcShort)}</span>`
            : '';
        const collapseBtn = !isFrameCard
            ? `<button type="button" class="iface-branch-collapse" data-branch-toggle="${esc(n.key)}" aria-label="Toggle branch" hidden></button>`
            : '';
        const branchHandles = opts.onBranch && n.screenId && !isFrameCard
            ? `<button type="button" class="iface-auto-branch iface-auto-branch-right" data-auto-branch="right" aria-label="Branch next ${itemNoun} right from ${esc(n.label)}" title="Add connected ${itemNoun} to the right (Tab)">+</button><button type="button" class="iface-auto-branch iface-auto-branch-bottom" data-auto-branch="bottom" aria-label="Branch next ${itemNoun} below ${esc(n.label)}" title="Add connected ${itemNoun} below (Shift+Enter)">+</button>`
            : '';
        return `<div class="erd-table iface-node${part ? ' iface-part' : ''}${n.kind === 'endpoint' ? ' iface-endpoint' : ''}${n.quiet ? ' iface-node-quiet' : ''}${selectedKeys.has(n.key) ? ' selected' : ''}${n.pinned ? ' iface-pinned' : ''}" role="listitem" tabindex="${roving && n.key !== activeKey ? -1 : 0}" data-node="${esc(n.key)}" data-shape="${esc(n.shape)}" data-shape-source="${n.shapeSource}" data-lane="${esc(n.lane)}" data-auth-zone="${esc(n.authZone || 'public')}" data-kind="${esc(n.kind || '')}" data-screen-key="${esc(n.screenKey || '')}" data-access="${esc(access)}" data-outline="${n.screenId ? 'yes' : 'no'}" data-page-state="${esc(n.state || 'normal')}"
            ${isFrame(n) ? ` title="${esc(frameLabel(n))}"` : ''} aria-label="${isFrame(n) ? esc(frameLabel(n)) : esc(`${n.label}${n.method ? `, ${n.method}` : ''}${n.route ? `, ${n.route}` : ''}${n.note ? `. ${n.note}` : ''}. ${kind}${accessOpen ? ', open' : ', needs a login'}${n.screenId ? '' : ', no page outline yet'}. Enter opens.`)}"
            style="transform: translate(${n.x}px, ${n.y}px); width: ${n.w}px; height: ${n.h}px">
            ${isFrameCard ? '' : `<header class="erd-table-head iface-node-head">${healthDot}<span class="iface-glyph" title="${esc(kind)}${n.shapeSource === 'default' ? ' (default)' : ''}">${shapeGlyph(n.shape)}</span><strong title="${esc(n.label)}">${esc(n.label)}</strong>${accessMark}</header>`}
            ${endpoint ? '' : method}${thumb}${isFrameCard ? '' : `<small class="iface-route" title="${esc(n.route)}">${endpoint ? `${method}<span class="iface-endpoint-path">${route}</span>` : `<span class="iface-route-path">${route}</span>${sourceTag}`}</small>`}${comment}
            ${opts.onConnect && n.screenId ? `<button type="button" class="iface-port" data-wire-source aria-label="Drag to link from ${esc(n.label)}" title="Drag to link to another page">+</button>` : ''}
            ${collapseBtn}${branchHandles}
        </div>`;
    }).join('');
    const byKeyEl = new Map([...nodesEl.querySelectorAll('[data-node]')].map((n) => [n.dataset.node, n]));

    // ---- sticky notes: free annotations kept out of page counts -------------------------------------
    const noteEls = new Map();
    const noteSaveTimers = new Map();
    const placeNote = (note) => {
        const card = noteEls.get(note.id);
        if (!card) return;
        card.style.transform = `translate(${note.x}px, ${note.y}px)`;
        card.style.width = `${NOTE.w}px`;
    };
    const growNoteText = (ta) => {
        if (!ta) return;
        ta.style.height = 'auto';
        ta.style.height = `${Math.max(44, Math.min(150, ta.scrollHeight))}px`;
    };
    function persistNotes() {
        if (!notesEnabled) return;
        // Keep in-memory drafts (including a still-empty note just dragged) so typing later
        // enriches the same object instead of an orphaned clone the next save would drop.
        opts.onNotesChange?.(cleanNotes(notes));
    }
    function scheduleNoteSave(id) {
        clearTimeout(noteSaveTimers.get(id));
        noteSaveTimers.set(id, setTimeout(() => { noteSaveTimers.delete(id); persistNotes(); }, 450));
    }
    function removeNote(note) {
        clearTimeout(noteSaveTimers.get(note.id));
        noteSaveTimers.delete(note.id);
        notes = notes.filter((item) => item.id !== note.id);
        const card = noteEls.get(note.id);
        if (card) card.remove();
        noteEls.delete(note.id);
        persistNotes();
    }
    function startNoteDrag(event, note, card) {
        if (event.button !== 0) return;
        event.preventDefault();
        event.stopPropagation();
        const zoom = view?.zoom || 1;
        const startX = event.clientX, startY = event.clientY;
        const originX = note.x, originY = note.y;
        let moved = false;
        const onMove = (ev) => {
            const dx = ev.clientX - startX, dy = ev.clientY - startY;
            if (!moved && Math.hypot(dx, dy) < 3) return;
            moved = true;
            note.x = Math.round((originX + dx / zoom) * 100) / 100;
            note.y = Math.round((originY + dy / zoom) * 100) / 100;
            placeNote(note);
        };
        const finish = (ev) => {
            window.removeEventListener('pointermove', onMove);
            window.removeEventListener('pointerup', finish);
            window.removeEventListener('pointercancel', finish);
            card.style.pointerEvents = '';
            card.classList.remove('iface-note-dragging');
            if (!moved) return;
            // Hit-test rendered boxes with the dragged note excluded and pointer-events off, so
            // the note itself can never mask the page card it is dropped onto.
            const boxes = [];
            byKeyEl.forEach((nodeEl, key) => {
                if (nodeEl.hidden) return;
                const r = nodeEl.getBoundingClientRect();
                boxes.push({ id: key, x: r.left, y: r.top, w: r.width, h: r.height });
            });
            noteEls.forEach((noteEl, id) => {
                if (id === note.id || !noteEl.isConnected) return;
                const r = noteEl.getBoundingClientRect();
                boxes.push({ id: `note:${id}`, x: r.left, y: r.top, w: r.width, h: r.height });
            });
            const target = noteDropTarget(boxes, { x: ev.clientX, y: ev.clientY }, note.id);
            const targetNode = target && !String(target).startsWith('note:') ? model.byKey.get(target) : null;
            if (targetNode) {
                note.x = Math.round(targetNode.x + targetNode.w + 16);
                note.y = Math.round(targetNode.y);
                placeNote(note);
            }
            persistNotes();
        };
        card.style.pointerEvents = 'none';
        card.classList.add('iface-note-dragging');
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', finish);
        window.addEventListener('pointercancel', finish);
    }
    function appendNote(note) {
        const card = document.createElement('article');
        card.className = 'iface-sticky-note';
        card.dataset.noteId = note.id;
        card.setAttribute('aria-label', 'Sticky note');
        card.innerHTML = `<header class="iface-note-head" data-note-drag><span class="iface-note-grip" aria-hidden="true">⋮⋮</span><span class="iface-note-title">Note</span><button type="button" class="iface-note-del" data-note-delete aria-label="Delete note" title="Delete note">×</button></header><textarea class="iface-note-text" rows="2" maxlength="${NOTE.maxText}" placeholder="Write a note…" aria-label="Sticky note text"></textarea>`;
        const ta = card.querySelector('.iface-note-text');
        ta.value = note.text;
        card.querySelector('[data-note-drag]').addEventListener('pointerdown', (ev) => {
            if (ev.target.closest('[data-note-delete]')) return;
            startNoteDrag(ev, note, card);
        });
        card.querySelector('[data-note-delete]').addEventListener('click', (ev) => {
            ev.preventDefault();
            ev.stopPropagation();
            removeNote(note);
        });
        card.addEventListener('pointerdown', (ev) => ev.stopPropagation());
        ta.addEventListener('pointerdown', (ev) => ev.stopPropagation());
        ta.addEventListener('keydown', (ev) => ev.stopPropagation());
        ta.addEventListener('input', () => {
            note.text = ta.value;
            growNoteText(ta);
            scheduleNoteSave(note.id);
        });
        ta.addEventListener('blur', () => {
            clearTimeout(noteSaveTimers.get(note.id));
            noteSaveTimers.delete(note.id);
            if (!ta.value.trim()) { removeNote(note); return; }
            note.text = ta.value.trim();
            ta.value = note.text;
            growNoteText(ta);
            persistNotes();
        });
        notesEl.append(card);
        noteEls.set(note.id, card);
        placeNote(note);
        requestAnimationFrame(() => growNoteText(ta));
        return card;
    }
    function renderNotes() {
        if (!notesEl) return;
        notesEl.replaceChildren();
        noteEls.clear();
        if (!notesEnabled) return;
        for (const note of notes) appendNote(note);
    }
    function addNoteAt(x, y) {
        if (!notesEnabled) return;
        const cascade = (notes.length % 5) * 22;
        const note = {
            id: `note-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 6)}`,
            text: '',
            x: Math.round(x + cascade),
            y: Math.round(y + cascade),
        };
        notes = [...notes, note];
        const card = appendNote(note);
        requestAnimationFrame(() => card.querySelector('textarea')?.focus());
    }
    renderNotes();

    function rebuildSpatialGrid() {
        spatialGrid.clear();
        const hidden = layout.hiddenKeys || new Set();
        for (const n of model.nodes) {
            if (hidden.has(n.key)) continue;
            spatialGrid.insert(n.key, { x: n.x, y: n.y, w: n.w, h: n.h });
        }
    }
    function syncTreeVisibility() {
        const hidden = layout.hiddenKeys || new Set();
        const collapsedCounts = layout.collapsedCounts || new Map();
        const childCounts = layout.childCounts || new Map();
        for (const n of model.nodes) {
            const card = byKeyEl.get(n.key);
            if (!card) continue;
            card.hidden = hidden.has(n.key);
            const toggle = card.querySelector('[data-branch-toggle]');
            if (toggle) {
                const count = childCounts.get(n.key) || 0;
                const collapsedCount = collapsedCounts.get(n.key) || 0;
                const showToggle = layoutMode === 'tree' && count > 0;
                toggle.hidden = !showToggle;
                if (showToggle) {
                    toggle.textContent = collapsedCount > 0 ? `+${collapsedCount}` : '−';
                    toggle.title = collapsedCount > 0 ? `Expand ${collapsedCount} hidden page(s)` : 'Collapse branch';
                    toggle.setAttribute('aria-expanded', String(collapsedCount === 0));
                }
            }
        }
    }
    const hydrateVisibleMiniStencils = createRafCoalescer(() => {
        if (!liveStencilHtmlByKey.size || !view) return;
        const vw = viewport.clientWidth || 1000, vh = viewport.clientHeight || 600;
        const pad = 320;
        const vpBound = new Bound(
            (-view.x - pad) / view.zoom,
            (-view.y - pad) / view.zoom,
            (vw + pad * 2) / view.zoom,
            (vh + pad * 2) / view.zoom
        );
        const visibleKeys = spatialGrid.search(vpBound);
        for (const key of visibleKeys) {
            const html = liveStencilHtmlByKey.get(key);
            if (!html) continue;
            const frameEl = byKeyEl.get(key)?.querySelector('iframe[data-mini-stencil-key]');
            if (frameEl && !frameEl.srcdoc) frameEl.srcdoc = html;
            liveStencilHtmlByKey.delete(key);
        }
    });
    rebuildSpatialGrid();
    syncTreeVisibility();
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
        const hidden = layout.hiddenKeys || new Set();
        for (const node of model.nodes) {
            if (skip.has(node.key) || hidden.has(node.key)) continue;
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
    // Flow arrows are labelled by type. Site-wide menu links (chrome, or "nav" links from the flow map) stay hidden
    // until the show-all toggle is on, so the default view is readable.
    const FLOW_LABELS = FLOW_LABELS_PUBLIC;
    function flowType(e) { return classifyFlowEdge(e); }
    const isGuidanceLink = (e) => [e.from, e.to].some((k) => model.byKey.get(k)?.lane === 'guidance');
    const isMenuLink = (e) => e.kind !== 'parent' && (Boolean(e.chrome) || /^nav\b/i.test(String(e.label || '')));
    function drawEdges() {
        const { derived, joined } = layout.strip ? sequenceEdges() : { derived: [], joined: new Set() };
        const hidden = layout.hiddenKeys || new Set();
        const directions = new Set(model.edges.filter(edge => edge.kind !== 'parent').map(({ from, to }) => JSON.stringify([from, to])));
        lines.setAttribute('width', String(layout.width + 80));
        lines.setAttribute('height', String(layout.height + 80));
        edgeMidpoints.clear();
        const allEdges = [...model.edges, ...derived];
        lines.innerHTML = `<defs><marker id="iface-arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="currentColor"/></marker>${FLOW_TYPES.map((t) => `<marker id="iface-arrow-${t}" class="iface-arrow-${t}" markerWidth="11" markerHeight="11" refX="9" refY="5.5" orient="auto" markerUnits="userSpaceOnUse"><path d="M1,1 L10,5.5 L1,10 L3.2,5.5 z"/></marker>`).join('')}</defs>` +
            allEdges.map((e, idx) => {
                const a = model.byKey.get(e.from), b = model.byKey.get(e.to);
                if (!a || !b || hidden.has(a.key) || hidden.has(b.key)) return '';
                const reciprocal = e.kind !== 'parent' && directions.has(JSON.stringify([e.to, e.from]));
                const ports = computeBestPorts(a, b, { reciprocalOffset: reciprocal ? 13 : 0 });
                const [x1, y1] = ports.startPoint;
                const [x2, y2] = ports.endPoint;
                const horizontal = ports.horizontal;
                const skip = new Set([a.key, b.key]);
                const blocked = (x1 === x2 || y1 === y2) && hits(x1, y1, x2, y2, skip);
                const useOrtho = edgeStyle === 'orthogonal' || (edgeStyle === 'auto' && (e.kind === 'parent' || blocked));
                let d = '';
                let mid = [(x1 + x2) / 2, (y1 + y2) / 2];
                if (useOrtho && !layout.strip) {
                    const searchHull = Bound.fromPoints([ports.startPoint, ports.endPoint]).expand(90);
                    const obsKeys = spatialGrid.search(searchHull);
                    const obstacles = [];
                    for (const k of obsKeys) {
                        if (k === a.key || k === b.key) continue;
                        const ob = model.byKey.get(k);
                        if (ob) obstacles.push(ob);
                    }
                    const pts = generateOrthogonalPath({
                        startBound: a,
                        endBound: b,
                        startPoint: ports.startPoint,
                        endPoint: ports.endPoint,
                        obstacles,
                        pad: 18,
                    });
                    d = pointsToRoundedSvgPath(pts, 8);
                    mid = longestSegmentMidpoint(pts);
                } else {
                    d = generateCurvePath(x1, y1, x2, y2, horizontal);
                }
                const isSelected = selectedEdge && selectedEdge.from === e.from && selectedEdge.to === e.to;
                const flow = flowType(e);
                return `<g class="iface-edge${e.chrome ? ' iface-edge-chrome' : ''}${isSelected ? ' selected' : ''}" ${flow ? `data-flow="${flow}" ` : ''}${isMenuLink(e) || isGuidanceLink(e) ? 'data-menu="yes" ' : ''}${e.derived ? '' : `data-edge-index="${idx}" `}${joined.has(e) ? 'data-seq="true" ' : ''}data-kind="${esc(e.kind)}" data-from="${esc(e.from)}" data-to="${esc(e.to)}" data-chrome="${e.chrome ? 'yes' : 'no'}" data-mid-x="${mid[0]}" data-mid-y="${mid[1]}"><path class="iface-edge-hit" d="${d}"/><path class="erd-line" d="${d}" marker-end="${flow ? `url(#iface-arrow-${flow})` : 'url(#iface-arrow)'}"/>${flow ? `<text class="iface-edge-type" x="${mid[0]}" y="${mid[1] - 6}">${esc(flowEdgeLabel(e, flow))}</text>` : e.label ? `<text x="${mid[0]}" y="${mid[1] - 6}">${esc(e.label)}</text>` : ''}</g>`;
            }).join('');
        labelsPlaced = false;
        const els = [...lines.querySelectorAll('.iface-edge')];
        for (const elEdge of els) {
            edgeMidpoints.set(elEdge, [Number(elEdge.dataset.midX) || 0, Number(elEdge.dataset.midY) || 0]);
        }
        return els;
    }
    let labelsPlaced = false;
    let labelZoom = null;
    let edges = drawEdges();
    const canFilterLinks = edges.some((edge) => edge.dataset.kind !== 'sequence');
    function setAllLinks(show) {
        lines.classList.toggle('selected-links-only', canFilterLinks && !show);
    }
    setAllLinks(opts.showAllLinks !== false);
    // Hovering a page highlights its in and out arrows and dims the rest, like selecting it.
    let hoverKey = null;
    function markHover(key) {
        if (key === hoverKey) return;
        hoverKey = key;
        lines.classList.toggle('has-hover-page', Boolean(key));
        edges.forEach((edge) => edge.classList.toggle('hover-related', Boolean(key) && (edge.dataset.from === key || edge.dataset.to === key)));
    }
    nodesEl.addEventListener('pointerover', (e) => { if (!selectedKey && !selectedEdge) markHover(e.target.closest('[data-node]')?.dataset.node || null); });
    nodesEl.addEventListener('pointerleave', () => markHover(null));

    // Keep reciprocal and dense-hub captions distinct without changing navigation paths.
    function placeEdgeLabels() {
        if (labelsPlaced || !el.isConnected) return;
        const occupied = model.nodes.map((n) => ({ x: n.x - 4, y: n.y - 4, width: n.w + 8, height: n.h + 8 }));
        // Reserve the heading strip, including counts and capture status.
        for (const lane of layout.lanes) occupied.push({ x: lane.x, y: lane.y - 4, width: lane.w, height: 36 });
        const overlaps = (a, b) => a.x < b.x + b.width + 4 && a.x + a.width + 4 > b.x && a.y < b.y + b.height + 4 && a.y + a.height + 4 > b.y;
        for (const text of lines.querySelectorAll('.iface-edge text')) {
            const path = text.parentElement.querySelector('path');
            const length = path.getTotalLength();
            const start = path.getPointAtLength(0), end = path.getPointAtLength(length);
            const normal = { x: -(end.y - start.y) / (length || 1), y: (end.x - start.x) / (length || 1) };
            text.removeAttribute('visibility');
            const original = text.getBBox();
            const dx = original.x - Number(text.getAttribute('x')), dy = original.y - Number(text.getAttribute('y'));
            let placed = false;
            const spread = 1 / Math.min(1, Math.max(0.2, view?.zoom || 1));
            for (const offset of [0, 16, -16, 32, -32, 48, -48, 64, -64, 80, -80, 120, -120, 160, -160, 200, -200, 260, -260].map((o) => o * spread)) {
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
        const hidden = layout.hiddenKeys || new Set();
        for (const n of model.nodes) {
            if (hidden.has(n.key)) continue;
            const x = n.x * scale + ox, y = n.y * scale + oy;
            const w = Math.max(3, n.w * scale), h = Math.max(2, n.h * scale);
            ctx.fillStyle = selectedKeys.has(n.key) ? '#f97316' : (laneColors[n.lane] || '#64748b');
            ctx.globalAlpha = selectedKeys.has(n.key) ? 1 : 0.72;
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
    let viewAnim = 0;
    function applyView() {
        stage.style.transform = `translate(${view.x}px, ${view.y}px) scale(${view.zoom})`;
        const grid = 24 * view.zoom;
        viewport.style.backgroundSize = `${grid}px ${grid}px`;
        viewport.style.backgroundPosition = `${view.x % grid}px ${view.y % grid}px`;
        viewport.classList.toggle('iface-grid-quiet', view.zoom < 0.4);
        viewport.dataset.lod = view.zoom < 0.35 ? 'far' : (view.zoom >= 0.95 ? 'close' : 'work');
        lines.style.setProperty('--iface-zoom', String(view.zoom));
        if (typeof placeEdgeLabels === 'function' && labelZoom !== view.zoom) { labelZoom = view.zoom; labelsPlaced = false; placeEdgeLabels(); }
        $('.erd-zoom').textContent = `${Math.round(view.zoom * 100)}%`;
        drawMinimap();
        updateStripArrows();
        hydrateVisibleMiniStencils.schedule(null);
        opts.onViewChange?.(view);
    }
    function animateViewTo(target, durationMs = 280) {
        cancelAnimationFrame(viewAnim);
        const reduced = typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
        if (!view || reduced || durationMs <= 0) {
            view = { ...target };
            applyView();
            return;
        }
        const from = { ...view };
        const start = performance.now();
        const stepAnim = (now) => {
            const t = Math.min(1, (now - start) / durationMs);
            const ease = 1 - (1 - t) ** 3;
            view = {
                x: from.x + (target.x - from.x) * ease,
                y: from.y + (target.y - from.y) * ease,
                zoom: from.zoom + (target.zoom - from.zoom) * ease,
            };
            applyView();
            if (t < 1) viewAnim = requestAnimationFrame(stepAnim);
            else viewAnim = 0;
        };
        viewAnim = requestAnimationFrame(stepAnim);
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
        const hidden = layout.hiddenKeys || new Set();
        for (const node of model.nodes || []) if (!hidden.has(node.key)) include(node.x, node.y, node.w, node.h);
        for (const note of notes) include(note.x, note.y, NOTE.w, 84);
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
        const floor = layout.large ? 0.82 : layout.focus === 'tree' ? (vw > 680 ? 0.73 : 0.82) : 0.55;
        const zoom = layout.strip ? 1 : Math.min(1, Math.max(floor, Math.min((vw - pad * 2) / b.w, (vh - pad * 2) / b.h)));
        let x = (b.w * zoom + pad * 2 <= vw)
            ? (vw - b.w * zoom) / 2 - b.x * zoom
            : pad - b.x * zoom;
        let y = layout.strip ? stripCenterY(zoom, b) : Math.max(64, (vh - b.h * zoom) / 2) - b.y * zoom;
        const sectioned = layout.focus === 'tree' && layout.lanes?.length;
        if (sectioned) y = (mobileBranchWrap?.offsetHeight ? 54 : pad) - Math.min(...layout.lanes.map(l => l.y)) * zoom;
        if (!sectioned && !layout.strip && b.h * zoom > vh - pad * 2 && model.nodes.length) {
            // Tall horizontal trees center their root/leftmost spine vertically, so opening at y=0
            // shows empty canvas above Home. Frame the root or leftmost node at vertical center instead.
            const anchor = (layout.rootKey && model.byKey.get(layout.rootKey))
                || model.nodes.reduce((best, n) => (!best || n.x < best.x || (n.x === best.x && n.y < best.y) ? n : best), null);
            if (anchor && Number.isFinite(anchor.y)) {
                y = Math.round(vh / 2 - (anchor.y + (anchor.h || NODE.h) / 2) * zoom);
            }
        }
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

    // ---- journey / scene frames & walkthrough presentation --------------------------------
    function nextFrameId() {
        const used = new Set(frames.map(f => f.id));
        for (let i = 1; ; i += 1) {
            const id = `frame-${i}`;
            if (!used.has(id)) return id;
        }
    }
    function persistFrames() {
        const presentBtn = $('[data-iface="present"]');
        if (presentBtn) presentBtn.hidden = frames.length === 0;
        if (opts.onFramesChange) {
            opts.onFramesChange(frames.map((f, idx) => ({ ...f, order: Number.isInteger(f.order) ? f.order : idx })));
        }
    }
    function frameContainsNode(frame, node) {
        if (!frame || !node) return false;
        const cx = node.x + node.w / 2, cy = node.y + node.h / 2;
        return cx >= frame.x && cx <= frame.x + frame.w && cy >= frame.y && cy <= frame.y + frame.h;
    }
    function frameMembers(frame) {
        return stripMode ? [] : model.nodes.filter((n) => frameContainsNode(frame, n));
    }
    function syncCollapsedFrames() {
        const hiddenByFrame = new Set();
        for (const f of frames) {
            if (!f.collapsed) continue;
            for (const n of frameMembers(f)) hiddenByFrame.add(n.key);
        }
        for (const n of model.nodes) {
            const card = byKeyEl.get(n.key);
            if (!card) continue;
            const hide = Boolean(layout.hiddenKeys?.has(n.key) || hiddenByFrame.has(n.key));
            card.hidden = hide;
            card.classList.toggle('iface-hidden-by-frame', hiddenByFrame.has(n.key));
        }
    }
    function focusFrame(frame) {
        if (!frame || !viewport) return;
        selectedFrameId = frame.id;
        const vw = viewport.clientWidth || 800;
        const vh = readableHeight();
        const fw = frame.collapsed ? 220 : frame.w;
        const fh = frame.collapsed ? 96 : frame.h;
        const pad = 64;
        const zoom = Math.max(MIN_ZOOM, Math.min(1.1, Math.min((vw - pad * 2) / Math.max(fw, 1), (vh - pad * 2) / Math.max(fh, 1))));
        animateViewTo({
            x: Math.round((vw - fw * zoom) / 2 - frame.x * zoom),
            y: Math.round((vh - fh * zoom) / 2 - frame.y * zoom),
            zoom,
        }, 260);
        renderFrames();
        renderGroupTabs();
    }
    function renderGroupTabs() {
        if (!groupTabsEl) return;
        const ordered = orderedPresentFrames();
        groupTabsEl.hidden = !showGroupTabs || ordered.length === 0;
        if (groupTabsEl.hidden) { groupTabsEl.innerHTML = ''; return; }
        groupTabsEl.innerHTML = ordered.map((f) => {
            const active = f.id === selectedFrameId ? ' is-active' : '';
            const color = FRAME_COLORS.includes(f.color) ? f.color : 'slate';
            const count = frameMembers(f).length;
            return `<button type="button" class="iface-group-tab${active}" data-group-tab="${esc(f.id)}" data-color="${esc(color)}" title="${esc(f.title)} (${count} ${itemNoun}s)${f.collapsed ? ' · Collapsed' : ''}"><span class="iface-group-dot" aria-hidden="true"></span><span class="iface-group-label">${esc(f.title)}</span>${f.collapsed ? '<span class="iface-group-fold" aria-hidden="true">▸</span>' : ''}</button>`;
        }).join('');
    }
    function renderFrames() {
        if (!framesEl) return;
        el.classList.toggle('iface-has-frames', frames.length > 0);
        const presentBtn = $('[data-iface="present"]');
        if (presentBtn) presentBtn.hidden = frames.length === 0;
        framesEl.innerHTML = frames.map((f) => {
            const sel = f.id === selectedFrameId ? ' selected' : '';
            const collapsed = Boolean(f.collapsed);
            const color = FRAME_COLORS.includes(f.color) ? f.color : 'slate';
            const fw = collapsed ? 220 : f.w;
            const fh = collapsed ? 96 : f.h;
            const count = frameMembers(f).length;
            return `<section class="iface-frame${sel}${collapsed ? ' is-collapsed' : ''}" data-frame-id="${esc(f.id)}" data-color="${esc(color)}" style="transform: translate(${f.x}px, ${f.y}px); width: ${fw}px; height: ${fh}px">
                <header class="iface-frame-head" data-frame-drag="${esc(f.id)}">
                    <strong class="iface-frame-title" title="Double-click to rename">${esc(f.title)}</strong>
                    ${opts.onFramesChange ? `<span class="iface-frame-actions">
                        <button type="button" class="iface-frame-btn" data-frame-collapse="${esc(f.id)}" title="${collapsed ? 'Expand group' : 'Collapse group into proxy card'}" aria-label="${collapsed ? 'Expand group' : 'Collapse group'}">${collapsed ? '▸' : '▾'}</button>
                        <button type="button" class="iface-frame-btn" data-frame-color="${esc(f.id)}" title="Cycle frame colour" aria-label="Cycle frame colour">●</button>
                        <button type="button" class="iface-frame-btn" data-frame-del="${esc(f.id)}" title="Remove frame" aria-label="Remove frame">×</button>
                    </span>` : ''}
                </header>
                ${collapsed ? `<div class="iface-frame-proxy-body" data-frame-collapse="${esc(f.id)}" title="Click to expand group"><span>${count} ${itemNoun}${count === 1 ? '' : 's'} folded</span></div>` : ''}
                ${opts.onFramesChange && !collapsed ? `<span class="iface-frame-resize" data-frame-resize="${esc(f.id)}" aria-hidden="true"></span>` : ''}
            </section>`;
        }).join('');
        syncCollapsedFrames();
        renderGroupTabs();
    }
    function placeFrameEl(frame) {
        const box = framesEl?.querySelector(`[data-frame-id="${CSS.escape(frame.id)}"]`);
        if (!box) return;
        box.style.transform = `translate(${frame.x}px, ${frame.y}px)`;
        box.style.width = `${frame.w}px`;
        box.style.height = `${frame.h}px`;
    }
    function createFrameFromSelection() {
        const picked = [...selectedKeys].map(k => model.byKey.get(k)).filter(Boolean);
        let x, y, w, h;
        if (picked.length) {
            const minX = Math.min(...picked.map(n => n.x));
            const minY = Math.min(...picked.map(n => n.y));
            const maxX = Math.max(...picked.map(n => n.x + n.w));
            const maxY = Math.max(...picked.map(n => n.y + n.h));
            x = Math.round(minX - 28);
            y = Math.round(minY - 52);
            w = Math.max(240, Math.round(maxX - minX + 56));
            h = Math.max(180, Math.round(maxY - minY + 80));
        } else {
            const vw = viewport.clientWidth || 800, vh = readableHeight();
            const z = view?.zoom || 1, vx = view?.x || 0, vy = view?.y || 0;
            w = 480; h = 320;
            x = Math.round((vw / 2 - vx) / z - w / 2);
            y = Math.round((vh / 2 - vy) / z - h / 2);
        }
        const prefix = isStoryboard ? 'Scene' : 'Flow';
        const frameObj = {
            id: nextFrameId(),
            title: `${prefix} ${frames.length + 1}`,
            x, y, w, h,
            color: FRAME_COLORS[(frames.length % (FRAME_COLORS.length - 1)) + 1] || 'orange',
            order: frames.length,
        };
        frames.push(frameObj);
        selectedFrameId = frameObj.id;
        renderFrames();
        persistFrames();
    }
    function orderedPresentFrames() {
        return [...frames].sort((a, b) => (a.order ?? 9999) - (b.order ?? 9999) || a.y - b.y || a.x - b.x);
    }
    function focusPresentFrame(idx) {
        if (!presentState) return;
        const list = presentState.order;
        if (!list.length) { exitPresent(); return; }
        presentState.index = ((idx % list.length) + list.length) % list.length;
        const f = list[presentState.index];
        const vw = viewport.clientWidth || 800, vh = readableHeight();
        const pad = 48;
        const zoom = Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, Math.min((vw - pad * 2) / f.w, (vh - pad * 2) / f.h, 1.35)));
        const x = (vw - f.w * zoom) / 2 - f.x * zoom;
        const y = Math.max(24, (vh - f.h * zoom) / 2) - f.y * zoom;
        fitted = null;
        animateViewTo({ x, y, zoom });
        framesEl?.querySelectorAll('.iface-frame').forEach(elF => elF.classList.toggle('presenting', elF.dataset.frameId === f.id));
        const label = presentBar?.querySelector('[data-present-label]');
        if (label) label.textContent = `${presentState.index + 1} / ${list.length} · ${f.title}`;
        opts.onPresentFrame?.(f, presentState.index, list.length);
    }
    function startPresent() {
        const order = orderedPresentFrames();
        if (!order.length) return;
        select(null);
        presentState = { index: 0, order, prevView: view ? { ...view } : null };
        el.classList.add('iface-presenting');
        if (presentBar) presentBar.hidden = false;
        focusPresentFrame(0);
    }
    function exitPresent() {
        if (!presentState) return;
        const prev = presentState.prevView;
        presentState = null;
        el.classList.remove('iface-presenting');
        if (presentBar) presentBar.hidden = true;
        framesEl?.querySelectorAll('.iface-frame.presenting').forEach(elF => elF.classList.remove('presenting'));
        if (prev) animateViewTo(prev, 220);
    }
    renderFrames();

    // ---- multi-selection, alignment guides & directional ghost branching --------------------
    function clearGuides() {
        if (guidesEl) guidesEl.innerHTML = '';
    }
    function renderGuides(guides = [], gaps = []) {
        if (!guidesEl) return;
        if (!guides.length && !gaps.length) { guidesEl.innerHTML = ''; return; }
        const inv = 1 / Math.max(0.1, view?.zoom || 1);
        const sw = (1.25 * inv).toFixed(2);
        const dash = `${(4 * inv).toFixed(1)} ${(3 * inv).toFixed(1)}`;
        const lineSvg = guides.map(g => g.axis === 'x'
            ? `<line class="iface-guide-line" x1="${g.pos}" y1="${g.from}" x2="${g.pos}" y2="${g.to}" stroke-width="${sw}" stroke-dasharray="${dash}"/>`
            : `<line class="iface-guide-line" x1="${g.from}" y1="${g.pos}" x2="${g.to}" y2="${g.pos}" stroke-width="${sw}" stroke-dasharray="${dash}"/>`).join('');
        const gapSvg = gaps.map(g => {
            if (g.axis === 'x') {
                const tick = 5 * inv;
                return `<g class="iface-guide-gap" stroke-width="${sw}"><line x1="${g.from}" y1="${g.pos}" x2="${g.to}" y2="${g.pos}"/><line x1="${g.from}" y1="${g.pos - tick}" x2="${g.from}" y2="${g.pos + tick}"/><line x1="${g.to}" y1="${g.pos - tick}" x2="${g.to}" y2="${g.pos + tick}"/></g>`;
            }
            const tick = 5 * inv;
            return `<g class="iface-guide-gap" stroke-width="${sw}"><line x1="${g.pos}" y1="${g.from}" x2="${g.pos}" y2="${g.to}"/><line x1="${g.pos - tick}" y1="${g.from}" x2="${g.pos + tick}" y2="${g.from}"/><line x1="${g.pos - tick}" y1="${g.to}" x2="${g.pos + tick}" y2="${g.to}"/></g>`;
        }).join('');
        guidesEl.setAttribute('width', String(layout.width + 400));
        guidesEl.setAttribute('height', String(layout.height + 400));
        guidesEl.innerHTML = lineSvg + gapSvg;
    }
    function hideGhost() {
        if (ghostLayer) ghostLayer.innerHTML = '';
    }
    function showGhost(node, direction) {
        if (!ghostLayer || !node) return;
        const gx = direction === 'right' ? node.x + node.w + NODE.gapX : node.x;
        const gy = direction === 'bottom' ? node.y + node.h + NODE.gapY : node.y;
        const [x1, y1] = direction === 'right' ? [node.x + node.w, node.y + node.h / 2] : [node.x + node.w / 2, node.y + node.h];
        const [x2, y2] = direction === 'right' ? [gx, gy + node.h / 2] : [gx + node.w / 2, gy];
        const d = generateCurvePath(x1, y1, x2, y2, direction === 'right');
        ghostLayer.innerHTML = `<svg class="iface-ghost-line" width="${Math.max(layout.width, gx + node.w) + 60}" height="${Math.max(layout.height, gy + node.h) + 60}"><path d="${d}"/></svg>
            <div class="iface-ghost-card" style="transform: translate(${gx}px, ${gy}px); width: ${node.w}px; height: ${node.h}px"><span>+ New ${itemNoun}</span></div>`;
    }
    function syncSelectionUI({ focus = false } = {}) {
        byKeyEl.forEach((nodeEl, k) => nodeEl.classList.toggle('selected', selectedKeys.has(k)));
        el.classList.toggle('iface-multi-active', selectedKeys.size > 1);
        selectedKey = selectedKeys.size === 1 ? [...selectedKeys][0] : null;
        lines.classList.toggle('has-selected-page', Boolean(selectedKey));
        edges.forEach(edge => {
            edge.classList.remove('selected');
            edge.classList.toggle('related', Boolean(selectedKey) && (edge.dataset.from === selectedKey || edge.dataset.to === selectedKey));
        });
        if (multiBar) {
            const showMulti = !stripMode && selectedKeys.size >= 2;
            multiBar.hidden = !showMulti;
            if (showMulti) {
                const countEl = multiBar.querySelector('[data-multi-count]');
                if (countEl) countEl.textContent = `${selectedKeys.size} selected`;
                const distH = multiBar.querySelector('[data-multi-dist="h"]');
                const distV = multiBar.querySelector('[data-multi-dist="v"]');
                if (distH) distH.hidden = selectedKeys.size < 3;
                if (distV) distV.hidden = selectedKeys.size < 3;
            }
        }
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
        hideGhost();
        drawMinimap();
        opts.onSelect?.(node);
        const selectedScreens = [...selectedKeys]
            .map((k) => model.byKey.get(k))
            .filter((n) => n && n.kind !== 'endpoint')
            .map((n) => ({
                id: n.screenId || n.screenKey || n.key,
                label: n.label || n.route || n.key,
                route: n.route || '',
                auth_zone: n.authZone || n.lane || 'public',
                source_file: n.sourceFile || '',
            }));
        el.dispatchEvent(new CustomEvent('decisions:canvas-selection', {
            bubbles: true,
            detail: { screens: selectedScreens },
        }));
    }

    function select(key, { focus = false, additive = false } = {}) {
        selectedEdge = null;
        const valid = key && model.byKey.has(key) ? key : null;
        if (!valid) {
            selectedKeys.clear();
        } else if (additive) {
            if (selectedKeys.has(valid)) selectedKeys.delete(valid);
            else selectedKeys.add(valid);
        } else {
            selectedKeys.clear();
            selectedKeys.add(valid);
        }
        syncSelectionUI({ focus });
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
        if (card) {
            card.style.transform = `translate(${node.x}px, ${node.y}px)`;
            card.style.width = `${node.w}px`;
            card.style.height = `${node.h}px`;
        }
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
    function applyDrag(g, clientX, clientY, altKey = false) {
        const node = model.byKey.get(g.node);
        if (!node) return;
        let dxWorld = (clientX - g.start[0]) / view.zoom;
        let dyWorld = (clientY - g.start[1]) / view.zoom;
        const groupNodes = g.groupNodes || [node];

        if (!stripMode && !altKey && !snapStride.shouldSkip()) {
            const rawBounds = groupNodes.map((n) => {
                const orig = g.groupOrigins.get(n.key);
                return new Bound(orig[0] + dxWorld, orig[1] + dyWorld, n.w, n.h);
            });
            const combined = Bound.union(rawBounds);
            if (combined) {
                const t0 = performance.now();
                const snapped = snapEngine.align(combined, view.zoom);
                snapStride.reportCost(performance.now() - t0);
                dxWorld += snapped.dx;
                dyWorld += snapped.dy;
                renderGuides(snapped.guides, snapped.gaps);
            }
        } else if (altKey) {
            clearGuides();
        }

        for (const n of groupNodes) {
            const orig = g.groupOrigins.get(n.key);
            let nx = orig[0] + dxWorld;
            let ny = orig[1] + dyWorld;
            if (!stripMode && snapGrid && !altKey) {
                nx = Math.round(nx / GRID_STEP) * GRID_STEP;
                ny = Math.round(ny / GRID_STEP) * GRID_STEP;
            }
            n.x = nx;
            n.y = ny;
            placeCard(n);
            spatialGrid.update(n.key, { x: n.x, y: n.y, w: n.w, h: n.h });
        }

        if (groupNodes.length === 1) {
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
        }
        if (frames.length) {
            framesEl?.querySelectorAll('.iface-frame').forEach((fEl) => {
                const f = frames.find(item => item.id === fEl.dataset.frameId);
                fEl.classList.toggle('iface-frame-drop', Boolean(f && frameContainsNode(f, node)));
            });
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
        layout = layoutIface(model, { aspect: opts.aspect || 1.6, pinned: pins, strip: stripMode, mode: layoutMode, altitude, collapsed: collapsedKeys });
        el.dataset.altitude = altitude;
        lanesEl.innerHTML = renderLanesHtml();
        syncBranches();
        syncTreeVisibility();
        for (const node of model.nodes) placeCard(node);
        rebuildSpatialGrid();
        edges = drawEdges();
        markRelated();
        drawMinimap();
        hydrateVisibleMiniStencils.schedule(null);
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
    function openInlineEdgeEditor(edgeEl, edgeObj) {
        const fromNode = model.byKey.get(edgeObj.from);
        const toNode = model.byKey.get(edgeObj.to);
        if (!opts.onEdgeUpdate || !fromNode?.screenId || !toNode?.screenId) return;
        viewport.querySelector('.iface-edge-inline-input')?.remove();
        const mid = edgeMidpoints.get(edgeEl) || [(fromNode.x + fromNode.w / 2 + toNode.x + toNode.w / 2) / 2, (fromNode.y + fromNode.h / 2 + toNode.y + toNode.h / 2) / 2];
        const input = document.createElement('input');
        input.type = 'text';
        input.className = 'iface-edge-inline-input';
        input.maxLength = 80;
        input.placeholder = 'Transition label…';
        input.value = edgeObj.label || '';
        input.style.left = `${Math.round(mid[0] * view.zoom + view.x)}px`;
        input.style.top = `${Math.round(mid[1] * view.zoom + view.y)}px`;
        let done = false;
        const finish = async (commit) => {
            if (done) return;
            done = true;
            const next = input.value.trim();
            input.remove();
            if (commit && next !== (edgeObj.label || '').trim()) {
                try { await opts.onEdgeUpdate(fromNode, toNode, next); } catch { /* host reports toast */ }
            }
        };
        input.addEventListener('keydown', (ke) => {
            ke.stopPropagation();
            if (ke.key === 'Enter') { ke.preventDefault(); finish(true); }
            else if (ke.key === 'Escape') { ke.preventDefault(); finish(false); }
        });
        input.addEventListener('blur', () => finish(true));
        viewport.append(input);
        input.focus();
        input.select();
    }

    viewport.addEventListener('pointerover', (e) => {
        const branchBtn = e.target.closest('[data-auto-branch]');
        if (!branchBtn) return;
        const card = branchBtn.closest('[data-node]');
        const node = card && model.byKey.get(card.dataset.node);
        if (node) showGhost(node, branchBtn.dataset.autoBranch);
    });
    viewport.addEventListener('pointerout', (e) => {
        if (e.target.closest('[data-auto-branch]')) hideGhost();
    });

    viewport.addEventListener('pointerdown', (e) => {
        if (e.button !== 0 || !view) return;
        clearTimeout(clickTimer);
        if (e.target.closest('.iface-edge-inline-input')) return;

        const branchToggle = e.target.closest('[data-branch-toggle]');
        if (branchToggle) {
            e.stopPropagation();
            const key = branchToggle.dataset.branchToggle;
            if (collapsedKeys.has(key)) collapsedKeys.delete(key);
            else collapsedKeys.add(key);
            relayoutPinned();
            return;
        }
        const autoBranch = e.target.closest('[data-auto-branch]');
        if (autoBranch) {
            e.stopPropagation();
            const card = autoBranch.closest('[data-node]');
            const node = card && model.byKey.get(card.dataset.node);
            if (node && opts.onBranch) {
                const dir = autoBranch.dataset.autoBranch;
                const x = Math.round(dir === 'right' ? node.x + node.w + NODE.gapX : node.x);
                const y = Math.round(dir === 'bottom' ? node.y + node.h + NODE.gapY : node.y);
                hideGhost();
                opts.onBranch(node, { x, y, direction: dir });
            }
            return;
        }
        const frameCollapse = e.target.closest('[data-frame-collapse]');
        if (frameCollapse) {
            e.stopPropagation();
            const f = frames.find(item => item.id === frameCollapse.dataset.frameCollapse);
            if (f) {
                f.collapsed = !f.collapsed;
                renderFrames();
                drawEdges();
                persistFrames();
            }
            return;
        }
        const frameDel = e.target.closest('[data-frame-del]');
        if (frameDel) {
            e.stopPropagation();
            frames = frames.filter(f => f.id !== frameDel.dataset.frameDel);
            if (selectedFrameId === frameDel.dataset.frameDel) selectedFrameId = null;
            renderFrames();
            persistFrames();
            return;
        }
        const frameColor = e.target.closest('[data-frame-color]');
        if (frameColor) {
            e.stopPropagation();
            const f = frames.find(item => item.id === frameColor.dataset.frameColor);
            if (f) {
                const idx = FRAME_COLORS.indexOf(f.color || 'slate');
                f.color = FRAME_COLORS[(idx + 1) % FRAME_COLORS.length];
                renderFrames();
                persistFrames();
            }
            return;
        }
        const frameResize = e.target.closest('[data-frame-resize]');
        if (frameResize) {
            e.stopPropagation();
            const f = frames.find(item => item.id === frameResize.dataset.frameResize);
            if (f) {
                selectedFrameId = f.id;
                gesture = {
                    kind: 'frame-resize',
                    frame: f,
                    start: [e.clientX, e.clientY],
                    origSize: [f.w, f.h],
                    id: e.pointerId,
                    moved: false,
                };
            }
            return;
        }
        const frameDrag = e.target.closest('[data-frame-drag]');
        if (frameDrag) {
            e.stopPropagation();
            const f = frames.find(item => item.id === frameDrag.dataset.frameDrag);
            if (f) {
                selectedFrameId = f.id;
                const contained = stripMode ? [] : model.nodes.filter(n => frameContainsNode(f, n));
                const nodeOrigins = new Map(contained.map(n => [n.key, [n.x, n.y]]));
                gesture = {
                    kind: 'frame-move',
                    frame: f,
                    contained,
                    nodeOrigins,
                    origPos: [f.x, f.y],
                    start: [e.clientX, e.clientY],
                    id: e.pointerId,
                    moved: false,
                };
            }
            return;
        }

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
        const wantMarquee = !target && !stripMode && (marqueeMode || e.shiftKey);
        if (wantMarquee) {
            const vr = viewport.getBoundingClientRect();
            const wx = (e.clientX - vr.left - view.x) / view.zoom;
            const wy = (e.clientY - vr.top - view.y) / view.zoom;
            gesture = {
                kind: 'marquee',
                start: [e.clientX, e.clientY],
                worldStart: [wx, wy],
                id: e.pointerId,
                moved: false,
                additive: e.shiftKey && selectedKeys.size > 0,
            };
            return;
        }
        gesture = {
            start: [e.clientX, e.clientY], origin: [view.x, view.y], moved: false,
            node: target?.key || null, id: e.pointerId, dragging: false,
            additive: Boolean(e.shiftKey || e.metaKey || e.ctrlKey),
            nodeOrigin: target ? [target.x, target.y] : null,
        };
    });
    viewport.addEventListener('pointermove', (e) => {
        if (wire?.id === e.pointerId) {
            const bounds = viewport.getBoundingClientRect();
            const rawX = (e.clientX - bounds.left - view.x) / view.zoom;
            const rawY = (e.clientY - bounds.top - view.y) / view.zoom;
            const origin = [wire.from.x + wire.from.w, wire.from.y + wire.from.h / 2];
            const { point } = resolveConnectorDragPoint({ origin, point: [rawX, rawY], shift: e.shiftKey });
            draftWire.firstElementChild.setAttribute('d', curve(origin[0], origin[1], point[0], point[1]));
            return;
        }
        if (!gesture) return;
        const dx = e.clientX - gesture.start[0], dy = e.clientY - gesture.start[1];
        if (!gesture.moved && Math.hypot(dx, dy) < 4) return;
        if (!gesture.moved) {
            try { viewport.setPointerCapture(gesture.id); } catch { /* synthetic pointer */ }
            if (gesture.kind === 'marquee') {
                if (marqueeEl) { marqueeEl.hidden = false; }
            } else if (gesture.node) {
                gesture.dragging = true;
                const node = model.byKey.get(gesture.node);
                gesture.reorder = Boolean(opts.onReorder && layout.strip && node && isFrame(node));
                gesture.rest = new Map();
                gesture.springs = neighborsOf(gesture.node).filter((other) => !other.pinned || other.key === gesture.node);
                for (const other of gesture.springs) gesture.rest.set(other.key, [other.x, other.y]);
                const groupNodes = (!gesture.reorder && selectedKeys.has(gesture.node) && selectedKeys.size > 1)
                    ? [...selectedKeys].map(k => model.byKey.get(k)).filter(Boolean)
                    : (node ? [node] : []);
                gesture.groupNodes = groupNodes;
                gesture.groupOrigins = new Map(groupNodes.map(n => [n.key, [n.x, n.y]]));
                for (const gn of groupNodes) byKeyEl.get(gn.key)?.classList.add('iface-dragging');
                if (gesture.reorder) gesture.springs = [];
                else snapEngine.setMovingBounds(groupNodes.map(n => n.key), model.nodes.filter(n => !(layout.hiddenKeys?.has(n.key))));
                snapStride.reset();
            }
        }
        gesture.moved = true;
        gesture.last = [dx, dy];
        gesture.altKey = e.altKey;
        if (raf) return;
        raf = requestAnimationFrame(() => {
            raf = 0;
            if (!gesture) return;
            if (gesture.kind === 'marquee') {
                const vr = viewport.getBoundingClientRect();
                const curX = (gesture.start[0] + gesture.last[0] - vr.left - view.x) / view.zoom;
                const curY = (gesture.start[1] + gesture.last[1] - vr.top - view.y) / view.zoom;
                const rx = Math.min(gesture.worldStart[0], curX);
                const ry = Math.min(gesture.worldStart[1], curY);
                const rw = Math.abs(curX - gesture.worldStart[0]);
                const rh = Math.abs(curY - gesture.worldStart[1]);
                if (marqueeEl) {
                    marqueeEl.style.transform = `translate(${rx}px, ${ry}px)`;
                    marqueeEl.style.width = `${rw}px`;
                    marqueeEl.style.height = `${rh}px`;
                }
                const hitsIds = spatialGrid.search({ x: rx, y: ry, w: rw, h: rh });
                if (!gesture.additive) selectedKeys.clear();
                for (const k of hitsIds) selectedKeys.add(k);
                byKeyEl.forEach((elCard, k) => elCard.classList.toggle('selected', selectedKeys.has(k)));
            } else if (gesture.kind === 'frame-move') {
                const ddx = gesture.last[0] / view.zoom, ddy = gesture.last[1] / view.zoom;
                gesture.frame.x = Math.round(gesture.origPos[0] + ddx);
                gesture.frame.y = Math.round(gesture.origPos[1] + ddy);
                placeFrameEl(gesture.frame);
                for (const n of gesture.contained) {
                    const o = gesture.nodeOrigins.get(n.key);
                    n.x = Math.round(o[0] + ddx);
                    n.y = Math.round(o[1] + ddy);
                    placeCard(n);
                    spatialGrid.update(n.key, { x: n.x, y: n.y, w: n.w, h: n.h });
                }
                edges = drawEdges();
                drawMinimap();
            } else if (gesture.kind === 'frame-resize') {
                gesture.frame.w = Math.max(180, Math.round(gesture.origSize[0] + gesture.last[0] / view.zoom));
                gesture.frame.h = Math.max(120, Math.round(gesture.origSize[1] + gesture.last[1] / view.zoom));
                placeFrameEl(gesture.frame);
            } else if (gesture.reorder) {
                dragFrame(gesture, gesture.start[0] + gesture.last[0]);
            } else if (gesture.dragging) {
                applyDrag(gesture, gesture.start[0] + gesture.last[0], gesture.start[1] + gesture.last[1], gesture.altKey);
            } else {
                panGesture();
            }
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
                const rawX = (event.clientX - bounds.left - view.x) / view.zoom;
                const rawY = (event.clientY - bounds.top - view.y) / view.zoom;
                const origin = [activeWire.from.x + activeWire.from.w, activeWire.from.y + activeWire.from.h / 2];
                const { point } = resolveConnectorDragPoint({ origin, point: [rawX, rawY], shift: event.shiftKey });
                markWire(null);
                opts.onBranch(activeWire.from, { x: Math.round(point[0]), y: Math.round(point[1]) });
            } else {
                draftWire.firstElementChild.removeAttribute('d');
            }
            return;
        }
        const g = gesture;
        if (!g || g.id !== event.pointerId) return;
        if (g.moved) g.last = [event.clientX - g.start[0], event.clientY - g.start[1]];
        gesture = null;
        if (g.kind === 'marquee') {
            if (raf) { cancelAnimationFrame(raf); raf = 0; }
            if (marqueeEl) { marqueeEl.hidden = true; marqueeEl.style.width = '0px'; marqueeEl.style.height = '0px'; marqueeEl.style.transform = ''; }
            syncSelectionUI();
            return;
        }
        if (g.kind === 'frame-move') {
            if (g.moved) {
                for (const n of g.contained) {
                    pins[n.screenKey || n.key] = { x: n.x, y: n.y, pinned: true };
                    n.pinned = true;
                }
                if (g.contained.length) opts.onPin?.({ ...(pins) });
                persistFrames();
            }
            renderFrames();
            return;
        }
        if (g.kind === 'frame-resize') {
            if (g.moved) persistFrames();
            renderFrames();
            return;
        }
        if (g.reorder) { dragFrame(g, event.clientX); finishReorder(g); return; }
        if (g.dragging) {
            applyDrag(g, event.clientX, event.clientY, event.altKey);
            clearGuides();
            snapEngine.clear();
            framesEl?.querySelectorAll('.iface-frame-drop').forEach(elF => elF.classList.remove('iface-frame-drop'));
            const groupNodes = g.groupNodes || [model.byKey.get(g.node)].filter(Boolean);
            for (const gn of groupNodes) byKeyEl.get(gn.key)?.classList.remove('iface-dragging');
            if (groupNodes.length) {
                if (g.rest && groupNodes.length === 1) for (const other of g.springs || []) {
                    const rest = g.rest.get(other.key);
                    if (!rest || other.pinned) continue;
                    other.x = rest[0];
                    other.y = rest[1];
                }
                for (const gn of groupNodes) {
                    pins[gn.screenKey || gn.key] = { x: gn.x, y: gn.y, pinned: true };
                    gn.pinned = true;
                }
                relayoutPinned();
                opts.onPin?.({ ...(pins) });
            }
            return;
        }
        if (g.moved) { panGesture(); return; }
        if (g.node) {
            const key = g.node;
            const additive = g.additive;
            clickTimer = setTimeout(() => select(key, { additive }), 270);
        } else select(null);
    };
    viewport.addEventListener('pointerup', end);
    viewport.addEventListener('pointercancel', () => {
        clearGuides();
        snapEngine.clear();
        if (marqueeEl) marqueeEl.hidden = true;
        if (gesture?.reorder) {
            dropLine.hidden = true;
            byKeyEl.get(gesture.node)?.classList.remove('iface-dragging');
            relayoutPinned();
        }
        gesture = null; wire = null; markWire(null);
    });
    viewport.addEventListener('dblclick', (e) => {
        const frameTitle = e.target.closest('.iface-frame-title');
        if (frameTitle && opts.onFramesChange) {
            const box = frameTitle.closest('[data-frame-id]');
            const f = box && frames.find(item => item.id === box.dataset.frameId);
            if (f) {
                e.stopPropagation();
                e.preventDefault();
                const input = document.createElement('input');
                input.type = 'text';
                input.className = 'iface-frame-title-input';
                input.maxLength = 80;
                input.value = f.title;
                let done = false;
                const commit = (saveIt) => {
                    if (done) return;
                    done = true;
                    const next = input.value.trim();
                    if (saveIt && next && next !== f.title) { f.title = next; persistFrames(); }
                    renderFrames();
                };
                input.addEventListener('keydown', (ke) => {
                    ke.stopPropagation();
                    if (ke.key === 'Enter') { ke.preventDefault(); commit(true); }
                    else if (ke.key === 'Escape') { ke.preventDefault(); commit(false); }
                });
                input.addEventListener('blur', () => commit(true));
                frameTitle.replaceWith(input);
                input.focus();
                input.select();
                return;
            }
        }
        const edgeEl = e.target.closest('.iface-edge');
        if (edgeEl && !e.target.closest('[data-node]')) {
            const idx = Number(edgeEl.dataset.edgeIndex);
            const edgeObj = Number.isInteger(idx) ? model.edges[idx] : null;
            if (edgeObj) {
                e.stopPropagation();
                e.preventDefault();
                openInlineEdgeEditor(edgeEl, edgeObj);
                return;
            }
        }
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
            opts.onOpen?.(entry, 'design');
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
        const curNode = node ? model.byKey.get(node.dataset.node) : null;
        if (curNode && !stripMode && !e.metaKey && !e.ctrlKey && !e.altKey && opts.onBranch) {
            if (e.key === 'Tab' && !e.shiftKey) {
                e.preventDefault();
                opts.onBranch(curNode, { x: Math.round(curNode.x + curNode.w + NODE.gapX), y: Math.round(curNode.y), direction: 'right' });
                return;
            }
            if (e.key === 'Enter' && e.shiftKey) {
                e.preventDefault();
                opts.onBranch(curNode, { x: Math.round(curNode.x), y: Math.round(curNode.y + curNode.h + NODE.gapY), direction: 'bottom' });
                return;
            }
        }
        if (curNode && !layout.strip && !e.metaKey && !e.ctrlKey && !e.altKey && ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'].includes(e.key)) {
            const visibleNodes = orderedNodes.filter(n => !layout.hiddenKeys?.has(n.key));
            const neighbor = findSpatialNeighbor(curNode, visibleNodes, e.key);
            if (neighbor) {
                e.preventDefault();
                select(neighbor.key, { focus: true });
                byKeyEl.get(neighbor.key)?.focus({ preventScroll: true });
                reveal(neighbor.key, { readable: true });
                return;
            }
        }
        if (node && e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); opts.onOpen?.(curNode); return; }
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
        if (presentState) {
            if (e.key === 'Escape') { e.preventDefault(); exitPresent(); return; }
            if (e.key === 'ArrowRight' || e.key === ' ') { e.preventDefault(); focusPresentFrame(presentState.index + 1); return; }
            if (e.key === 'ArrowLeft') { e.preventDefault(); focusPresentFrame(presentState.index - 1); return; }
        }
        if (e.key === 'Escape' && (selectedKeys.size || selectedEdge) && !e.defaultPrevented) {
            e.preventDefault();
            if (selectedEdge) { selectEdge(null); return; }
            const key = selectedKey;
            select(null);
            if (key) byKeyEl.get(key)?.focus({ preventScroll: true });
            return;
        }
        if (e.target.matches('input, select, textarea')) return;
        if (!e.metaKey && !e.ctrlKey && !e.altKey && e.key.toLowerCase() === 'f' && opts.onFramesChange) {
            e.preventDefault();
            createFrameFromSelection();
            return;
        }
        if (!e.metaKey && !e.ctrlKey && !e.altKey && !e.shiftKey && e.key.toLowerCase() === 'g' && !stripMode) {
            e.preventDefault();
            showGroupTabs = !showGroupTabs;
            writePref('decisions.iface.groupTabs', showGroupTabs);
            renderGroupTabs();
            return;
        }
        if (!e.metaKey && !e.ctrlKey && !e.altKey && e.shiftKey && e.key.toLowerCase() === 'g' && !stripMode) {
            e.preventDefault();
            snapGrid = !snapGrid;
            writePref('decisions.iface.snapGrid', snapGrid);
            $('[data-iface="snap-grid"]')?.setAttribute('aria-pressed', String(snapGrid));
            return;
        }
        if (((e.shiftKey && !e.metaKey && !e.ctrlKey && e.key.toLowerCase() === 'a') || ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k')) && !stripMode) {
            e.preventDefault();
            openQuickAdd(lastPointer.x, lastPointer.y);
            return;
        }
        if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'z') { e.preventDefault(); (e.shiftKey ? opts.onRedo : opts.onUndo)?.(); }
    });

    viewport.addEventListener('pointermove', (e) => {
        const vr = viewport.getBoundingClientRect();
        lastPointer = { x: e.clientX - vr.left, y: e.clientY - vr.top };
    });

    function closeQuickAdd() {
        if (!quickAddEl) return;
        quickAddEl.hidden = true;
        quickAddEl.innerHTML = '';
    }
    function openQuickAdd(px, py) {
        if (!quickAddEl || stripMode) return;
        const items = [
            opts.onAddPage && { id: 'add-page', label: `Add ${itemNoun}`, hint: 'New page on map', run: () => opts.onAddPage() },
            opts.onAddEndpoint && !isStoryboard && { id: 'add-endpoint', label: 'Add endpoint', hint: 'API / Ajax route', run: () => opts.onAddEndpoint() },
            opts.onFramesChange && { id: 'add-frame', label: 'Add journey frame', hint: 'F', run: () => createFrameFromSelection() },
            { id: 'toggle-grid', label: snapGrid ? 'Disable 24px snap grid' : 'Enable 24px snap grid', hint: '⇧G', run: () => { snapGrid = !snapGrid; writePref('decisions.iface.snapGrid', snapGrid); $('[data-iface="snap-grid"]')?.setAttribute('aria-pressed', String(snapGrid)); } },
            { id: 'export-png', label: 'Export full sitemap PNG', hint: 'PNG', run: () => exportCanvasPng() },
            { id: 'fit', label: 'Fit map to view', hint: '0', run: () => fit() },
        ].filter(Boolean);
        quickAddEl.innerHTML = items.map((it, i) => `<button type="button" role="menuitem" class="iface-quick-add-item" data-qa="${i}"><span>${esc(it.label)}</span><kbd>${esc(it.hint)}</kbd></button>`).join('');
        quickAddEl.hidden = false;
        const vw = el.clientWidth || 800, vh = el.clientHeight || 500;
        const left = Math.max(12, Math.min(px, vw - 220));
        const top = Math.max(12, Math.min(py, vh - items.length * 36 - 20));
        quickAddEl.style.left = `${Math.round(left)}px`;
        quickAddEl.style.top = `${Math.round(top)}px`;
        quickAddEl.querySelectorAll('[data-qa]').forEach((btn) => {
            btn.addEventListener('click', () => {
                const action = items[Number(btn.dataset.qa)];
                closeQuickAdd();
                action?.run();
            });
        });
        quickAddEl.querySelector('button')?.focus();
    }
    el.addEventListener('pointerdown', (e) => {
        if (quickAddEl && !quickAddEl.hidden && !quickAddEl.contains(e.target)) closeQuickAdd();
    });
    el.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && quickAddEl && !quickAddEl.hidden) { e.preventDefault(); closeQuickAdd(); }
    });
    groupTabsEl?.addEventListener('click', (e) => {
        const btn = e.target.closest('[data-group-tab]');
        if (!btn) return;
        const f = frames.find((item) => item.id === btn.dataset.groupTab);
        if (f) focusFrame(f);
    });
    groupTabsEl?.addEventListener('keydown', (e) => {
        if (!e.altKey || (e.key !== 'ArrowUp' && e.key !== 'ArrowDown')) return;
        const btn = e.target.closest('[data-group-tab]');
        if (!btn) return;
        e.preventDefault();
        const ordered = orderedPresentFrames();
        const idx = ordered.findIndex((f) => f.id === btn.dataset.groupTab);
        const nextIdx = e.key === 'ArrowUp' ? idx - 1 : idx + 1;
        if (idx < 0 || nextIdx < 0 || nextIdx >= ordered.length) return;
        const [moved] = ordered.splice(idx, 1);
        ordered.splice(nextIdx, 0, moved);
        ordered.forEach((f, i) => { f.order = i; });
        renderGroupTabs();
        persistFrames();
        groupTabsEl.querySelector(`[data-group-tab="${CSS.escape(moved.id)}"]`)?.focus();
    });
    $('[data-iface="snap-grid"]')?.addEventListener('click', (e) => {
        snapGrid = !snapGrid;
        writePref('decisions.iface.snapGrid', snapGrid);
        e.currentTarget.setAttribute('aria-pressed', String(snapGrid));
    });
    // Keep section navigation on the canvas. A wide branch can contain many
    // columns, so give each visible page a direct keyboard and touch target.
    function syncBranches() {
        if (!mobileBranchWrap || !mobileBranchSelect || stripMode) return;
        const groups = new Map();
        for (const node of model.nodes) {
            if (layout.hiddenKeys?.has(node.key)) continue;
            const name = node.route === '/' ? 'Home' : node.section || node.branch;
            if (!name) continue;
            if (!groups.has(name)) groups.set(name, []);
            groups.get(name).push(node);
        }
        mobileBranchWrap.hidden = groups.size < 2;
        const names = [...new Set([...layout.lanes.map(l => l.label), ...groups.keys()])].filter(k => groups.has(k));
        mobileBranchSelect.innerHTML = '<option value="">Jump to page</option><option value="fit">All branches</option>' +
            names.map(name => `<option value="section:${esc(name)}">${esc(name)} (${groups.get(name).length})</option>`).join('') +
            names.map(name => {
            const entries = groups.get(name).sort((a, b) => a.x - b.x || a.y - b.y);
            return `<optgroup label="${esc(name)}">${entries.map(n =>
                `<option value="${esc(n.key)}">${esc(n.label)}</option>`).join('')}</optgroup>`;
        }).join('');
    }
    syncBranches();
    mobileBranchSelect?.addEventListener('change', () => {
        const value = mobileBranchSelect.value;
        mobileBranchSelect.value = '';
        if (!view || !value) return;
        if (selectedKey || selectedEdge || selectedKeys.size) select(null);
        if (value === 'fit') { fit(); return; }
        if (value.startsWith('section:')) {
            const group = model.nodes.filter(n => !layout.hiddenKeys?.has(n.key) &&
                (n.route === '/' ? 'Home' : n.section || n.branch) === value.slice(8));
            if (!group.length) return;
            const x = Math.min(...group.map(n => n.x)), y = Math.min(...group.map(n => n.y));
            const w = Math.max(...group.map(n => n.x + n.w)) - x;
            const h = Math.max(...group.map(n => n.y + n.h)) - y;
            const zoom = Math.max(MIN_ZOOM, Math.min(1, (viewport.clientWidth - 36) / w, (readableHeight() - 72) / h));
            fitted = null;
            animateViewTo({ x: viewport.clientWidth / 2 - (x + w / 2) * zoom,
                y: (readableHeight() + 50) / 2 - (y + h / 2) * zoom, zoom }, 240);
            return;
        }
        const target = model.byKey.get(value);
        if (!target) return;
        const zoom = Math.max(1, view.zoom);
        const top = mobileBranchWrap.offsetHeight + 12;
        view = { zoom, x: viewport.clientWidth / 2 - (target.x + target.w / 2) * zoom,
            y: (readableHeight() + top) / 2 - (target.y + target.h / 2) * zoom };
        fitted = null;
        applyView();
        setActivePage(target.key);
        byKeyEl.get(target.key)?.focus({ preventScroll: true });
    });

    // ---- docks & contextual multi-bar -------------------------------------------------
    const edgeStyles = ['auto', 'orthogonal', 'curved'];
    const edgeLabels = { auto: 'Auto', orthogonal: 'Ortho', curved: 'Curve' };
    function openOrphansDrawer(opener) {
        const orphans = model.orphans || [];
        const itemsHtml = orphans.length
            ? `<ul class="iface-orphans-list">${orphans.map((o, idx) => `<li class="iface-orphan-row" data-orphan-idx="${idx}">
                <div class="iface-orphan-info">
                    <strong>${esc(o.label)}</strong>
                    <small>${esc(o.route || 'no route')} · ${esc(o.reason || 'stale')}</small>
                </div>
                <div class="iface-orphan-actions">
                    ${opts.onRestoreOrphan && o.screenId ? `<button type="button" class="header-button" data-orphan-restore="${idx}">Restore</button>` : ''}
                    ${opts.onPruneOrphans && o.screenId ? `<button type="button" class="header-button" data-orphan-prune="${idx}">Prune</button>` : ''}
                </div>
            </li>`).join('')}</ul>`
            : '<p class="iface-orphans-empty">No stale or orphan screens.</p>';
        const footerHtml = opts.onPruneOrphans && orphans.some((o) => o.screenId)
            ? `<footer class="plan-drawer-foot"><button type="button" class="header-button" data-orphan-prune-all>Prune all stale</button></footer>`
            : '';
        const shell = openDrawer({
            title: `Stale / orphan screens (${orphans.length})`,
            opener,
            className: 'iface-orphans-drawer',
            html: `<div class="iface-orphans-body">${itemsHtml}</div>${footerHtml}`,
        });
        shell.drawer.querySelectorAll('[data-orphan-restore]').forEach((btn) => {
            btn.addEventListener('click', async () => {
                const entry = orphans[Number(btn.dataset.orphanRestore)];
                if (!entry) return;
                btn.disabled = true;
                try { await opts.onRestoreOrphan?.(entry); shell.close(); }
                catch { btn.disabled = false; }
            });
        });
        shell.drawer.querySelectorAll('[data-orphan-prune]').forEach((btn) => {
            btn.addEventListener('click', async () => {
                const entry = orphans[Number(btn.dataset.orphanPrune)];
                if (!entry) return;
                btn.disabled = true;
                try { await opts.onPruneOrphans?.([entry]); shell.close(); }
                catch { btn.disabled = false; }
            });
        });
        shell.drawer.querySelector('[data-orphan-prune-all]')?.addEventListener('click', async (ev) => {
            const btn = ev.currentTarget;
            btn.disabled = true;
            try { await opts.onPruneOrphans?.(orphans.filter((o) => o.screenId)); shell.close(); }
            catch { btn.disabled = false; }
        });
    }

    const act = {
        'add-page': () => opts.onAddPage?.($('[data-iface="add-page"]')),
        'add-note': () => {
            if (!notesEnabled) return;
            const zoom = view?.zoom || 1;
            const vw = viewport.clientWidth || 800, vh = viewport.clientHeight || 500;
            const x = ((vw / 2) - (view?.x || 0)) / zoom - NOTE.w / 2;
            const y = ((vh / 2) - (view?.y || 0)) / zoom - 40;
            addNoteAt(x, y);
        },
        'add-assets': () => opts.onAddAssets?.(),
        'add-endpoint': () => opts.onAddEndpoint?.($('[data-iface="add-endpoint"]')),
        orphans: () => openOrphansDrawer($('[data-iface="orphans"]')),
        'select-mode': () => {
            marqueeMode = !marqueeMode;
            $('[data-iface="select-mode"]')?.setAttribute('aria-pressed', String(marqueeMode));
            viewport.classList.toggle('iface-marquee-mode', marqueeMode);
        },
        'edge-style': () => {
            edgeStyle = edgeStyles[(edgeStyles.indexOf(edgeStyle) + 1) % edgeStyles.length];
            const lbl = $('[data-edge-style-label]');
            if (lbl) lbl.textContent = edgeLabels[edgeStyle];
            edges = drawEdges();
            markRelated();
            placeEdgeLabels();
        },
        'add-frame': () => createFrameFromSelection(),
        present: () => startPresent(),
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
    el.querySelectorAll('[data-altitude]').forEach((b) => b.addEventListener('click', () => {
        const nextAlt = b.dataset.altitude;
        if (!nextAlt || nextAlt === altitude) return;
        altitude = nextAlt;
        el.querySelectorAll('[data-altitude]').forEach((btn) => btn.setAttribute('aria-pressed', String(btn.dataset.altitude === altitude)));
        relayoutPinned();
        fit();
        opts.onAltitudeChange?.(altitude);
    }));
    el.querySelectorAll('[data-layout-mode]').forEach((b) => b.addEventListener('click', () => {
        const nextMode = b.dataset.layoutMode;
        if (!nextMode || (nextMode === layoutMode && altitude === 'flows')) return;
        layoutMode = nextMode;
        if (altitude !== 'flows') {
            altitude = 'flows';
            el.querySelectorAll('[data-altitude]').forEach((btn) => btn.setAttribute('aria-pressed', String(btn.dataset.altitude === altitude)));
            opts.onAltitudeChange?.(altitude);
        }
        el.querySelectorAll('[data-layout-mode]').forEach(btn => btn.setAttribute('aria-pressed', String(btn.dataset.layoutMode === layoutMode)));
        relayoutPinned();
        fit();
        opts.onLayoutModeChange?.(layoutMode);
    }));
    const commitPositions = (updates) => {
        if (!updates.length) return;
        for (const u of updates) {
            const n = model.byKey.get(u.key);
            if (!n) continue;
            n.x = u.x; n.y = u.y; n.pinned = true;
            pins[n.screenKey || n.key] = { x: n.x, y: n.y, pinned: true };
            placeCard(n);
            spatialGrid.update(n.key, { x: n.x, y: n.y, w: n.w, h: n.h });
        }
        relayoutPinned();
        opts.onPin?.({ ...(pins) });
    };
    multiBar?.querySelectorAll('[data-multi-align]').forEach((b) => b.addEventListener('click', () => {
        const picked = [...selectedKeys].map(k => model.byKey.get(k)).filter(Boolean);
        commitPositions(alignItems(picked, b.dataset.multiAlign));
    }));
    multiBar?.querySelectorAll('[data-multi-dist]').forEach((b) => b.addEventListener('click', () => {
        const picked = [...selectedKeys].map(k => model.byKey.get(k)).filter(Boolean);
        commitPositions(distributeItems(picked, b.dataset.multiDist));
    }));
    multiBar?.querySelector('[data-multi-frame]')?.addEventListener('click', () => createFrameFromSelection());
    presentBar?.querySelectorAll('[data-present]').forEach((b) => b.addEventListener('click', () => {
        const kind = b.dataset.present;
        if (kind === 'prev') focusPresentFrame(presentState.index - 1);
        else if (kind === 'next') focusPresentFrame(presentState.index + 1);
        else if (kind === 'play-scene') opts.onPresentPlayScene?.(presentState.order[presentState.index]);
        else exitPresent();
    }));
    el.querySelectorAll('[data-strip]').forEach((b) => b.addEventListener('click', () => {
        if (view) panTo(view.x - Number(b.dataset.strip) * (viewport.clientWidth || 800) * 0.8, view.y);
    }));
    const setHistory = (canUndo, canRedo) => { $('[data-iface="undo"]').disabled = !canUndo; $('[data-iface="redo"]').disabled = !canRedo; };
    setHistory(Boolean(opts.canUndo), Boolean(opts.canRedo));
    if (!opts.onAddPage) $('[data-iface="add-page"]').disabled = true;
    if (!opts.onAddAssets) { const aa = $('[data-iface="add-assets"]'); if (aa) aa.hidden = true; }
    if (!opts.onAddEndpoint) { const ae = $('[data-iface="add-endpoint"]'); if (ae) ae.hidden = true; }

    function setShot(key, shot) {
        const node = model.byKey.get(key);
        if (!node || node.lane === 'ajax' || node.lane === 'guidance' || node.kind === 'endpoint') return;
        if (node.pencil?.source === 'scene' && !isShotNode(node)) return;
        node.shot = { ...(node.shot || {}), ...shot };
        const card = byKeyEl.get(key);
        if (!card) return;
        const realShotSrc = shot?.thumb || shot?.image || '';
        if (!realShotSrc && (node.outline?.status === 'verified' || node.pencil?.status === 'ready') && !isShotNode(node)) return;
        if (realShotSrc) {
            const cls = isShotNode(node) ? 'iface-shot iface-shot-frame iface-shot-current' : 'iface-shot iface-shot-real iface-shot-current';
            const existing = card.querySelector('img.iface-shot-frame, img.iface-shot-real');
            if (existing && (existing.getAttribute('src') === realShotSrc || existing.dataset.shotSrc === realShotSrc)) {
                existing.classList.add('iface-shot-current');
                return;
            }
            const img = document.createElement('img');
            img.className = cls;
            img.alt = '';
            img.draggable = false;
            img.decoding = 'async';
            img.loading = 'eager';
            img.dataset.shotSrc = realShotSrc;
            img.src = realShotSrc;
            if (shot?.captured_at) img.title = `${isShotNode(node) ? 'Shot frame' : 'Captured'} ${shot.captured_at}`;
            const slot = card.querySelector('.iface-pencil-thumb, .iface-shot, .iface-mini-stencil, .iface-stencil-mini-wrap, .iface-card-content');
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
            const slot = card.querySelector('.iface-pencil-thumb, .iface-shot, .iface-mini-stencil, .iface-stencil-mini-wrap, .iface-card-content');
            if (slot) slot.replaceWith(img);
            else card.querySelector('.iface-node-head')?.insertAdjacentElement('afterend', img);
            return;
        }
        if (shot?.reason) {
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

    async function exportCanvasPng({ download = true, scale = 1.5, filename = 'sitemap.png' } = {}) {
        const b = contentBounds();
        const pad = 48;
        const rawW = Math.max(400, Math.ceil(b.w + pad * 2));
        const rawH = Math.max(300, Math.ceil(b.h + pad * 2));
        // Cap pixel budget so giant 100-page boards stay within browser canvas limits (~12000px max dim)
        const effScale = Math.min(scale, 8000 / Math.max(rawW, rawH, 1));
        const cw = Math.max(1, Math.round(rawW * effScale));
        const ch = Math.max(1, Math.round(rawH * effScale));
        const canvas = document.createElement('canvas');
        canvas.width = cw;
        canvas.height = ch;
        const ctx = canvas.getContext('2d');
        ctx.scale(effScale, effScale);
        ctx.fillStyle = '#0d1642';
        ctx.fillRect(0, 0, rawW, rawH);

        const ox = pad - b.x;
        const oy = pad - b.y;

        // 1. Lanes
        for (const l of layout.lanes || []) {
            ctx.fillStyle = 'rgba(27, 33, 64, 0.45)';
            ctx.strokeStyle = 'rgba(255, 255, 255, 0.14)';
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.roundRect(l.x + ox, l.y + oy, l.w, l.h, 12);
            ctx.fill();
            ctx.stroke();
            ctx.fillStyle = '#a5acc5';
            ctx.font = '600 13px -apple-system, BlinkMacSystemFont, sans-serif';
            ctx.fillText(`${l.label || l.id} (${l.count ?? 0})`, l.x + ox + 12, l.y + oy + 20);
        }

        // 2. Journey frames
        for (const f of frames) {
            const fw = f.collapsed ? 220 : f.w;
            const fh = f.collapsed ? 96 : f.h;
            ctx.fillStyle = f.collapsed ? '#202852' : 'rgba(249, 115, 22, 0.06)';
            ctx.strokeStyle = 'rgba(249, 115, 22, 0.5)';
            ctx.lineWidth = 1.5;
            ctx.beginPath();
            ctx.roundRect(f.x + ox, f.y + oy, fw, fh, 12);
            ctx.fill();
            ctx.stroke();
            ctx.fillStyle = '#ececf1';
            ctx.font = '600 12px -apple-system, BlinkMacSystemFont, sans-serif';
            ctx.fillText(f.title || 'Frame', f.x + ox + 10, f.y + oy + 20);
        }

        // 3. Edges (read live SVG path data)
        ctx.save();
        ctx.translate(ox, oy);
        for (const edgeG of lines.querySelectorAll('.iface-edge')) {
            if (edgeG.hidden) continue;
            const pathEl = edgeG.querySelector('path');
            const d = pathEl?.getAttribute('d');
            if (!d) continue;
            ctx.strokeStyle = edgeG.dataset.kind === 'parent' ? 'rgba(148, 163, 184, 0.55)' : 'rgba(249, 115, 22, 0.72)';
            ctx.lineWidth = edgeG.dataset.kind === 'parent' ? 1.5 : 1.8;
            ctx.setLineDash(edgeG.dataset.kind === 'parent' ? [4, 4] : []);
            ctx.stroke(new Path2D(d));
        }
        ctx.restore();

        // 4. Visible cards + loaded thumbnails
        const visibleNodes = model.nodes.filter((n) => !byKeyEl.get(n.key)?.hidden);
        for (const n of visibleNodes) {
            const x = n.x + ox;
            const y = n.y + oy;
            ctx.fillStyle = '#1b2140';
            ctx.strokeStyle = n.route === '/' ? '#f97316' : 'rgba(255, 255, 255, 0.22)';
            ctx.lineWidth = n.route === '/' ? 2 : 1;
            ctx.beginPath();
            ctx.roundRect(x, y, n.w, n.h, 10);
            ctx.fill();
            ctx.stroke();

            // Header bar
            ctx.fillStyle = '#202852';
            ctx.beginPath();
            ctx.roundRect(x + 1, y + 1, n.w - 2, 28, [9, 9, 0, 0]);
            ctx.fill();

            ctx.fillStyle = '#ececf1';
            ctx.font = '600 12px -apple-system, BlinkMacSystemFont, sans-serif';
            const title = String(n.label || n.route || n.key).slice(0, 26);
            ctx.fillText(title, x + 10, y + 19);

            // Thumbnail image if loaded
            const cardEl = byKeyEl.get(n.key);
            const img = cardEl?.querySelector('img');
            const bodyY = y + 32;
            const bodyH = Math.max(16, n.h - 54);
            if (img && img.complete && img.naturalWidth > 0) {
                try {
                    ctx.save();
                    ctx.beginPath();
                    ctx.roundRect(x + 6, bodyY, n.w - 12, bodyH, 6);
                    ctx.clip();
                    const scaleImg = (n.w - 12) / img.naturalWidth;
                    ctx.drawImage(img, x + 6, bodyY, n.w - 12, img.naturalHeight * scaleImg);
                    ctx.restore();
                } catch { /* cross-origin image skipped */ }
            } else {
                ctx.fillStyle = 'rgba(255, 255, 255, 0.04)';
                ctx.fillRect(x + 6, bodyY, n.w - 12, bodyH);
            }

            // Route footer
            if (n.route) {
                ctx.fillStyle = '#a5acc5';
                ctx.font = '11px ui-monospace, Menlo, monospace';
                ctx.fillText(String(n.route).slice(0, 28), x + 10, y + n.h - 8);
            }
        }

        const dataUrl = canvas.toDataURL('image/png');
        if (download) {
            const a = document.createElement('a');
            a.href = dataUrl;
            a.download = filename;
            a.click();
        }
        return { dataUrl, width: cw, height: ch, rawWidth: rawW, rawHeight: rawH, nodeCount: visibleNodes.length };
    }
    $('[data-iface="export-png"]')?.addEventListener('click', () => exportCanvasPng());

    return {
        el, dock, get layout() { return layout; }, fit, zoomAt, resetZoom, reveal, select, setHistory, setShot, setPageCount, setAdvanced, canFilterLinks, setAllLinks, exportPng: exportCanvasPng,
        get view() { return view; },
        get selectedKey() { return selectedKey; },
        mounted() {
            sizeToWindow();
            if (view) applyView(); else initialView();
            hydrateVisibleMiniStencils.flush();
            if (selectedKey) select(selectedKey);
            const focusNode = opts.focusKey && byKeyEl.get(opts.focusKey);
            if (focusNode) { setActivePage(opts.focusKey); quietFocus = true; focusNode.focus({ preventScroll: true }); quietFocus = false; }
        },
        destroy() { resizeObserver?.disconnect(); window.removeEventListener('resize', onResize); cancelAnimationFrame(frame); cancelAnimationFrame(raf); cancelAnimationFrame(viewAnim); hydrateVisibleMiniStencils.cancel(); clearTimeout(clickTimer); const hadPendingNotes = noteSaveTimers.size > 0; for (const timer of noteSaveTimers.values()) clearTimeout(timer); noteSaveTimers.clear(); if (hadPendingNotes) persistNotes(); el.remove(); },
    };
}
