/**
 * Photoshop-style Visual Plan Studio Editor for DecisionsAI Development threads.
 * Features:
 * - Docked/draggable left Photoshop icon tool rail + Foreground/Background swatches (Swap/Reset)
 * - Move/Select/Resize (V), Marquee (M), Brush/Pen (B), Eraser (E), Arrow/Line (L),
 *   Shapes Rect/Rounded/Ellipse (U), Page Frame (F), Inline Text with fonts (T),
 *   Paint Bucket Fill (G), Eyedropper (I), Image import + Cmd+V clipboard paste (P)
 * - Floating Undo/Redo controls on the top-right inside the canvas stage
 * - Right Layers panel (add, duplicate, reorder, visibility, lock, opacity, rename, delete)
 * - Canvas resize presets + custom WxH, Zoom controls, Save PNG, Export real multi-layer PSD,
 *   and Done -> attach PNG directly to the Development prompt.
 */

import { encodePsdBlob } from './psd-export.js';

const MAX_HISTORY = 60;
const FONT_FAMILIES = {
    sans: 'Inter, -apple-system, BlinkMacSystemFont, sans-serif',
    rounded: 'Quicksand, -apple-system, sans-serif',
    serif: 'Georgia, "Times New Roman", serif',
    mono: '"JetBrains Mono", ui-monospace, SFMono-Regular, monospace',
    display: 'Impact, "Arial Black", sans-serif',
};

const TOOL_LABELS = {
    move: 'Move',
    marquee: 'Marquee',
    pen: 'Brush',
    eraser: 'Eraser',
    arrow: 'Arrow',
    rect: 'Shape',
    frame: 'Page Frame',
    text: 'Text',
    fill: 'Fill',
    eyedropper: 'Eyedropper',
    image: 'Image',
};

const BRUSH_PRESETS = {
    pen: { size: 3, opacity: 1, soft: false },
    marker: { size: 8, opacity: 0.9, soft: false },
    highlighter: { size: 18, opacity: 0.35, soft: false },
    soft: { size: 14, opacity: 0.6, soft: true },
};

const TOOL_CURSORS = {
    move: 'default',
    marquee: 'crosshair',
    pen: 'crosshair',
    eraser: 'cell',
    arrow: 'crosshair',
    rect: 'crosshair',
    frame: 'crosshair',
    text: 'text',
    fill: 'crosshair',
    eyedropper: 'crosshair',
    image: 'copy',
};

function clamp(v, lo, hi) {
    return Math.max(lo, Math.min(hi, v));
}

function uid(prefix) {
    return `${prefix}_${Math.random().toString(36).slice(2, 9)}`;
}

function hexFromRgb(r, g, b) {
    return '#' + [r, g, b].map((n) => clamp(Math.round(n), 0, 255).toString(16).padStart(2, '0')).join('');
}

const _measureCanvas = typeof document !== 'undefined' ? document.createElement('canvas') : null;
const _measureCtx = _measureCanvas ? _measureCanvas.getContext('2d') : null;

function itemBounds(item) {
    if (!item) return null;
    if (item.type === 'pen' || item.type === 'eraser') {
        if (!item.points || !item.points.length) return null;
        let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
        for (const [x, y] of item.points) {
            if (x < minX) minX = x;
            if (y < minY) minY = y;
            if (x > maxX) maxX = x;
            if (y > maxY) maxY = y;
        }
        const pad = Math.max(6, (item.size || 3) / 2 + 4);
        return { x: minX - pad, y: minY - pad, w: Math.max(12, maxX - minX + pad * 2), h: Math.max(12, maxY - minY + pad * 2) };
    }
    if (item.type === 'text') {
        const size = item.fontSize || 22;
        const lines = String(item.text || '').split('\n');
        let maxW = 40;
        if (_measureCtx) {
            const weight = item.bold ? '700' : '500';
            const family = FONT_FAMILIES[item.fontKey] || FONT_FAMILIES.sans;
            _measureCtx.font = `${weight} ${size}px ${family}`;
            for (const line of lines) {
                const w = _measureCtx.measureText(line).width;
                if (w > maxW) maxW = w;
            }
        } else {
            const longest = Math.max(...lines.map((l) => l.length), 1);
            maxW = Math.max(40, longest * size * 0.58);
        }
        const estH = Math.max(size * 1.25, lines.length * size * 1.28);
        return { x: item.x - 4, y: item.y - size * 0.92, w: maxW + 8, h: estH + 4 };
    }
    if (item.type === 'image') {
        return { x: item.x, y: item.y, w: item.w, h: item.h };
    }
    const x = Math.min(item.x, item.x2);
    const y = Math.min(item.y, item.y2);
    const w = Math.abs(item.x2 - item.x);
    const h = Math.abs(item.y2 - item.y);
    return { x, y, w: Math.max(10, w), h: Math.max(10, h) };
}

function pointInBounds(px, py, b, pad = 6) {
    if (!b) return false;
    return px >= b.x - pad && px <= b.x + b.w + pad && py >= b.y - pad && py <= b.y + b.h + pad;
}

function boundsIntersect(a, b) {
    if (!a || !b) return false;
    return a.x <= b.x + b.w && a.x + a.w >= b.x && a.y <= b.y + b.h && a.y + a.h >= b.y;
}

function translateItem(item, dx, dy) {
    if (item.points) {
        item.points = item.points.map(([x, y]) => [x + dx, y + dy]);
    } else if (item.type === 'text' || item.type === 'image') {
        item.x += dx;
        item.y += dy;
    } else {
        item.x += dx;
        item.y += dy;
        item.x2 += dx;
        item.y2 += dy;
    }
}

function cloneItem(item) {
    const copy = { ...item };
    if (item.points) copy.points = item.points.map(([x, y]) => [x, y]);
    // Image elements stay shared by reference (immutable once loaded)
    return copy;
}

function cloneState(state) {
    return {
        width: state.width,
        height: state.height,
        bgColor: state.bgColor,
        bgTransparent: state.bgTransparent,
        activeLayerId: state.activeLayerId,
        selectedItemId: state.selectedItemId,
        layers: state.layers.map((l) => ({
            ...l,
            items: l.items.map(cloneItem),
        })),
    };
}

function drawRoundedRectPath(ctx, x, y, w, h, r) {
    const radius = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + radius, y);
    ctx.arcTo(x + w, y, x + w, y + h, radius);
    ctx.arcTo(x + w, y + h, x, y + h, radius);
    ctx.arcTo(x, y + h, x, y, radius);
    ctx.arcTo(x, y, x + w, y, radius);
    ctx.closePath();
}

function renderItem(ctx, item, imageCache) {
    ctx.save();
    ctx.globalAlpha = (ctx.globalAlpha ?? 1) * clamp(item.opacity ?? 1, 0.05, 1);
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';

    if (item.type === 'pen' || item.type === 'eraser') {
        if (item.type === 'eraser') {
            ctx.globalCompositeOperation = 'destination-out';
            ctx.strokeStyle = 'rgba(0,0,0,1)';
        } else {
            ctx.strokeStyle = item.color || '#1b2140';
            if (item.soft) {
                ctx.shadowColor = item.color || '#1b2140';
                ctx.shadowBlur = Math.max(4, (item.size || 12) * 0.65);
            }
        }
        ctx.lineWidth = item.size || (item.type === 'eraser' ? 22 : 3);
        ctx.beginPath();
        (item.points || []).forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
        if (item.points && item.points.length === 1) {
            ctx.lineTo(item.points[0][0] + 0.1, item.points[0][1] + 0.1);
        }
        ctx.stroke();
    } else if (item.type === 'erase_rect') {
        ctx.globalCompositeOperation = 'destination-out';
        ctx.fillStyle = 'rgba(0,0,0,1)';
        ctx.fillRect(item.x, item.y, item.x2 - item.x, item.y2 - item.y);
    } else if (item.type === 'rect') {
        const x = Math.min(item.x, item.x2);
        const y = Math.min(item.y, item.y2);
        const w = Math.abs(item.x2 - item.x);
        const h = Math.abs(item.y2 - item.y);
        const variant = item.shape || 'rect';
        ctx.strokeStyle = item.color || '#1b2140';
        ctx.lineWidth = item.size || 2;
        if (variant === 'ellipse') {
            ctx.beginPath();
            ctx.ellipse(x + w / 2, y + h / 2, Math.max(1, w / 2), Math.max(1, h / 2), 0, 0, Math.PI * 2);
            if (item.fillColor) {
                ctx.fillStyle = item.fillColor;
                ctx.fill();
            }
            ctx.stroke();
        } else if (variant === 'rounded') {
            drawRoundedRectPath(ctx, x, y, w, h, 14);
            if (item.fillColor) {
                ctx.fillStyle = item.fillColor;
                ctx.fill();
            }
            ctx.stroke();
        } else {
            if (item.fillColor) {
                ctx.fillStyle = item.fillColor;
                ctx.fillRect(x, y, w, h);
            }
            ctx.strokeRect(x, y, w, h);
        }
    } else if (item.type === 'arrow') {
        const { x, y, x2, y2 } = item;
        const size = item.size || 3;
        ctx.strokeStyle = item.color || '#f97316';
        ctx.fillStyle = item.color || '#f97316';
        ctx.lineWidth = size;
        ctx.beginPath();
        ctx.moveTo(x, y);
        ctx.lineTo(x2, y2);
        ctx.stroke();
        if (item.head !== false) {
            const angle = Math.atan2(y2 - y, x2 - x);
            const headLen = Math.max(11, size * 3.8);
            ctx.beginPath();
            ctx.moveTo(x2, y2);
            ctx.lineTo(x2 - headLen * Math.cos(angle - Math.PI / 6), y2 - headLen * Math.sin(angle - Math.PI / 6));
            ctx.lineTo(x2 - headLen * Math.cos(angle + Math.PI / 6), y2 - headLen * Math.sin(angle + Math.PI / 6));
            ctx.closePath();
            ctx.fill();
        }
    } else if (item.type === 'frame') {
        const x = Math.min(item.x, item.x2);
        const y = Math.min(item.y, item.y2);
        const w = Math.abs(item.x2 - item.x);
        const h = Math.abs(item.y2 - item.y);
        const accent = item.color || '#f97316';
        drawRoundedRectPath(ctx, x, y, w, h, 10);
        ctx.fillStyle = item.fillColor || 'rgba(255,255,255,0.92)';
        ctx.fill();
        ctx.strokeStyle = accent;
        ctx.lineWidth = Math.max(2, item.size || 2.5);
        ctx.stroke();
        // Top browser bar
        ctx.save();
        drawRoundedRectPath(ctx, x, y, w, h, 10);
        ctx.clip();
        ctx.fillStyle = 'rgba(249,115,22,0.14)';
        ctx.fillRect(x, y, w, 28);
        ctx.strokeStyle = 'rgba(249,115,22,0.35)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(x, y + 28);
        ctx.lineTo(x + w, y + 28);
        ctx.stroke();
        ['#ef4444', '#f59e0b', '#22c55e'].forEach((dot, idx) => {
            ctx.fillStyle = dot;
            ctx.beginPath();
            ctx.arc(x + 12 + idx * 11, y + 14, 3.2, 0, Math.PI * 2);
            ctx.fill();
        });
        ctx.fillStyle = '#9a3412';
        ctx.font = '600 13px Inter, -apple-system, sans-serif';
        ctx.fillText(item.label || 'Page', x + 46, y + 18);
        ctx.restore();
    } else if (item.type === 'text') {
        const weight = item.bold ? '700' : '500';
        const family = FONT_FAMILIES[item.fontKey] || FONT_FAMILIES.sans;
        const size = item.fontSize || 22;
        ctx.fillStyle = item.color || '#1b2140';
        ctx.font = `${weight} ${size}px ${family}`;
        const lines = String(item.text || '').split('\n');
        lines.forEach((line, idx) => {
            ctx.fillText(line, item.x, item.y + idx * size * 1.28);
        });
    } else if (item.type === 'image') {
        const img = imageCache.get(item.imageId);
        if (img && img.complete) {
            ctx.drawImage(img, item.x, item.y, item.w, item.h);
        }
    }
    ctx.restore();
}

export function createVisualPlanEditor(dialog, { onAttach, toast } = {}) {
    let activeOnAttach = onAttach;
    const canvas = dialog.querySelector('#visual-plan-canvas');
    const stage = dialog.querySelector('#vp-stage');
    const rail = dialog.querySelector('#vp-tool-rail');
    const railGrip = dialog.querySelector('#vp-rail-grip');
    const layersList = dialog.querySelector('#vp-layers-list');
    const textOverlay = dialog.querySelector('#vp-inline-text');
    const fileInput = dialog.querySelector('#vp-image-input');
    const fgSwatch = dialog.querySelector('#vp-fg-swatch');
    const bgSwatch = dialog.querySelector('#vp-bg-swatch');
    const fgPicker = dialog.querySelector('#vp-fg-picker');
    const bgPicker = dialog.querySelector('#vp-bg-picker');

    const sizeInput = dialog.querySelector('#vp-size');
    const sizeValue = dialog.querySelector('#vp-size-val');
    const opacityInput = dialog.querySelector('#vp-opacity');
    const opacityValue = dialog.querySelector('#vp-opacity-val');
    const activeToolBadge = dialog.querySelector('#vp-active-tool-badge');
    const fxPanel = dialog.querySelector('#vp-fx-panel');
    const fxShadowCheck = dialog.querySelector('#vp-fx-shadow');
    const fxShadowBlur = dialog.querySelector('#vp-fx-shadow-blur');
    const fxShadowColor = dialog.querySelector('#vp-fx-shadow-color');
    const fxGlowCheck = dialog.querySelector('#vp-fx-glow');
    const fxGlowBlur = dialog.querySelector('#vp-fx-glow-blur');
    const fxGlowColor = dialog.querySelector('#vp-fx-glow-color');
    const fxStrokeCheck = dialog.querySelector('#vp-fx-stroke');
    const fxStrokeW = dialog.querySelector('#vp-fx-stroke-w');
    const fxStrokeColor = dialog.querySelector('#vp-fx-stroke-color');
    const layerCtxMenu = dialog.querySelector('#vp-layer-context-menu');
    const fillCheck = dialog.querySelector('#vp-shape-fill');
    const shapeSelect = dialog.querySelector('#vp-shape-variant');
    const fontSelect = dialog.querySelector('#vp-font-family');
    const fontSizeInput = dialog.querySelector('#vp-font-size');
    const fontBoldBtn = dialog.querySelector('#vp-font-bold');
    const canvasPreset = dialog.querySelector('#vp-canvas-preset');
    const canvasWInput = dialog.querySelector('#vp-canvas-w');
    const canvasHInput = dialog.querySelector('#vp-canvas-h');
    const layerOpacityInput = dialog.querySelector('#vp-layer-opacity');
    const layerOpacityVal = dialog.querySelector('#vp-layer-opacity-val');
    const zoomLabel = dialog.querySelector('#vp-zoom-label');
    const undoBtn = dialog.querySelector('[data-vp-undo]');
    const redoBtn = dialog.querySelector('[data-vp-redo]');

    const imageCache = new Map();
    const offscreen = document.createElement('canvas');
    // Photoshop-style live brush/eraser size outline cursor
    const brushCursorEl = document.createElement('div');
    brushCursorEl.className = 'vp-brush-cursor';
    brushCursorEl.style.cssText = 'position:fixed;left:0;top:0;pointer-events:none;border-radius:9999px;border:1.5px solid #111;box-shadow:inset 0 0 0 1px #fff, 0 0 0 1px rgba(255,255,255,0.85);transform:translate(-50%,-50%);display:none;z-index:2147483647;';
    (stage || dialog).appendChild(brushCursorEl);
    let lastBrushClientX = 0;
    let lastBrushClientY = 0;
    let isPointerOverCanvas = false;
    function syncBrushCursor() {
        const isBrushTool = state.tool === 'pen' || state.tool === 'eraser';
        if (!isBrushTool || !isPointerOverCanvas) {
            brushCursorEl.style.display = 'none';
            return;
        }
        const rect = canvas.getBoundingClientRect();
        const scale = rect.width && canvas.width ? rect.width / canvas.width : 1;
        const diameter = Math.max(4, Math.round((state.size || 3) * scale));
        brushCursorEl.style.width = diameter + 'px';
        brushCursorEl.style.height = diameter + 'px';
        brushCursorEl.style.left = lastBrushClientX + 'px';
        brushCursorEl.style.top = lastBrushClientY + 'px';
        brushCursorEl.style.display = 'block';
    }
    canvas.addEventListener('pointerenter', (e) => {
        isPointerOverCanvas = true;
        lastBrushClientX = e.clientX;
        lastBrushClientY = e.clientY;
        syncBrushCursor();
    });
    canvas.addEventListener('pointermove', (e) => {
        isPointerOverCanvas = true;
        lastBrushClientX = e.clientX;
        lastBrushClientY = e.clientY;
        syncBrushCursor();
    });
    canvas.addEventListener('pointerleave', () => {
        isPointerOverCanvas = false;
        brushCursorEl.style.display = 'none';
    });


    const state = {
        width: 1200,
        height: 720,
        bgColor: '#ffffff',
        bgTransparent: false,
        fgColor: '#1b2140',
        tool: 'pen',
        brushPreset: 'pen',
        brushSoft: false,
        brushSize: 3,
        brushOpacity: 1,
        shapeFill: false,
        shapeVariant: 'rect',
        fontKey: 'sans',
        fontSize: 22,
        fontBold: false,
        zoom: 1,
        layers: [],
        activeLayerId: null,
        selectedItemId: null,
        marquee: null,
        currentOp: null,
        dragMode: null, // 'move' | 'resize' | 'marquee-move'
        dragStart: null,
        dragItemsSnapshot: null,
        history: [],
        historyIndex: -1,
    };

    function createEmptyLayer(name, kind = 'sketch') {
        return {
            id: uid('layer'),
            name,
            kind,
            visible: true,
            locked: false,
            opacity: 1,
            fx: {
                shadow: false,
                shadowBlur: 12,
                shadowColor: '#000000',
                glow: false,
                glowBlur: 14,
                glowColor: '#f97316',
                stroke: false,
                strokeWidth: 3,
                strokeColor: '#ffffff',
            },
            items: [],
        };
    }

    function ensureSketchLayer() {
        const current = activeLayer();
        if (current && !current.locked && (current.kind === 'sketch' || !current.kind)) {
            return current;
        }
        const count = state.layers.filter((l) => l.kind === 'sketch' || !l.kind).length;
        const layer = createEmptyLayer(`Layer ${count + 1}`, 'sketch');
        state.layers.push(layer);
        state.activeLayerId = layer.id;
        return layer;
    }

    function activeLayer() {
        return state.layers.find((l) => l.id === state.activeLayerId) || state.layers[state.layers.length - 1];
    }

    function pushHistory() {
        const snap = cloneState(state);
        state.history = state.history.slice(0, state.historyIndex + 1);
        state.history.push(snap);
        if (state.history.length > MAX_HISTORY) {
            state.history.shift();
        }
        state.historyIndex = state.history.length - 1;
        updateHistoryButtons();
    }

    function restoreSnapshot(snap) {
        if (!snap) return;
        const copy = cloneState(snap);
        state.width = copy.width;
        state.height = copy.height;
        state.bgColor = copy.bgColor;
        state.bgTransparent = copy.bgTransparent;
        state.layers = copy.layers;
        state.activeLayerId = copy.activeLayerId;
        state.selectedItemId = copy.selectedItemId;
        state.marquee = null;
        canvas.width = state.width;
        canvas.height = state.height;
        syncCanvasSizeInputs();
        syncSwatches();
        renderLayersPanel();
        render();
        updateHistoryButtons();
    }

    function undo() {
        if (state.historyIndex <= 0) return;
        state.historyIndex -= 1;
        restoreSnapshot(state.history[state.historyIndex]);
    }

    function redo() {
        if (state.historyIndex >= state.history.length - 1) return;
        state.historyIndex += 1;
        restoreSnapshot(state.history[state.historyIndex]);
    }

    function updateHistoryButtons() {
        if (undoBtn) undoBtn.disabled = state.historyIndex <= 0;
        if (redoBtn) redoBtn.disabled = state.historyIndex >= state.history.length - 1;
    }

    function resetDocument() {
        const base = createEmptyLayer('Layer 1');
        state.width = 1200;
        state.height = 720;
        state.bgColor = '#ffffff';
        state.bgTransparent = false;
        state.layers = [base];
        state.activeLayerId = base.id;
        state.selectedItemId = null;
        state.marquee = null;
        state.currentOp = null;
        state.history = [];
        state.historyIndex = -1;
        canvas.width = state.width;
        canvas.height = state.height;
        syncCanvasSizeInputs();
        syncSwatches();
        pushHistory();
        renderLayersPanel();
        render();
    }

    function syncSwatches() {
        if (fgSwatch) fgSwatch.style.background = state.fgColor;
        if (bgSwatch) bgSwatch.style.background = state.bgTransparent ? 'repeating-conic-gradient(#cbd5e1 0% 25%, #ffffff 0% 50%) 50% / 10px 10px' : state.bgColor;
        if (fgPicker) fgPicker.value = state.fgColor;
        if (bgPicker) bgPicker.value = state.bgColor;
    }

    function syncCanvasSizeInputs() {
        if (canvasWInput) canvasWInput.value = String(state.width);
        if (canvasHInput) canvasHInput.value = String(state.height);
        if (canvasPreset) {
            const key = `${state.width}x${state.height}`;
            const has = Array.from(canvasPreset.options).some((o) => o.value === key);
            canvasPreset.value = has ? key : 'custom';
        }
    }

    function syncContextualOptions() {
        let mode = state.tool;
        const selected = state.selectedItemId ? findItemById(state.selectedItemId) : null;
        if (mode === 'move' && selected) {
            mode = selected.item.type;
            const it = selected.item;
            if (it.type === 'text') {
                if (fontSelect) fontSelect.value = it.fontKey || 'sans';
                if (fontSizeInput) fontSizeInput.value = String(it.fontSize || 22);
                if (fontBoldBtn) fontBoldBtn.setAttribute('aria-pressed', String(Boolean(it.bold)));
            }
            if (opacityInput) {
                const opPct = Math.round(clamp(it.opacity ?? 1, 0.1, 1) * 100);
                opacityInput.value = String(opPct);
                if (opacityValue) opacityValue.textContent = `${opPct}%`;
            }
            if (sizeInput && it.size) {
                sizeInput.value = String(Math.round(it.size));
                if (sizeValue) sizeValue.textContent = `${Math.round(it.size)}px`;
            }
            if (fillCheck && (it.type === 'rect' || it.type === 'frame')) {
                fillCheck.checked = Boolean(it.fillColor);
            }
            if (shapeSelect && it.type === 'rect') {
                shapeSelect.value = it.shape || 'rect';
            }
        }
        dialog.querySelectorAll('[data-vp-opt]').forEach((node) => {
            const modes = (node.dataset.vpOpt || '').split(',');
            node.classList.toggle('hidden', !modes.includes(mode) && !modes.includes('all'));
        });
        if (activeToolBadge) {
            const baseLabel = TOOL_LABELS[state.tool] || 'Tool';
            activeToolBadge.textContent = (state.tool === 'move' && selected)
                ? `${baseLabel} · ${TOOL_LABELS[selected.item.type] || selected.item.type}`
                : baseLabel;
        }
        canvas.style.cursor = (state.tool === 'pen' || state.tool === 'eraser') ? 'none' : (TOOL_CURSORS[state.tool] || 'crosshair');
        syncBrushCursor();
    }

    function setTool(tool) {
        commitInlineText();
        if (tool === 'image') {
            fileInput?.click();
            return;
        }
        state.tool = tool;
        if (tool !== 'move') state.selectedItemId = null;
        if (tool !== 'marquee') state.marquee = null;
        dialog.querySelectorAll('[data-vp-tool]').forEach((btn) => {
            btn.setAttribute('aria-pressed', String(btn.dataset.vpTool === tool));
        });
        syncContextualOptions();
        render();
    }

    function renderLayerToOffscreen(layer, includeCurrentOp) {
        offscreen.width = state.width;
        offscreen.height = state.height;
        const octx = offscreen.getContext('2d');
        octx.clearRect(0, 0, state.width, state.height);
        for (const item of layer.items) {
            renderItem(octx, item, imageCache);
        }
        if (includeCurrentOp && state.currentOp && layer.id === state.activeLayerId) {
            renderItem(octx, state.currentOp, imageCache);
        }
        return offscreen;
    }

    function renderComposite(targetCanvas, { includeOverlays = true } = {}) {
        const ctx = targetCanvas.getContext('2d');
        ctx.clearRect(0, 0, targetCanvas.width, targetCanvas.height);
        if (!state.bgTransparent) {
            ctx.fillStyle = state.bgColor;
            ctx.fillRect(0, 0, targetCanvas.width, targetCanvas.height);
        } else if (includeOverlays) {
            // Subtle transparency checkerboard on live canvas only
            const sz = 16;
            for (let y = 0; y < targetCanvas.height; y += sz) {
                for (let x = 0; x < targetCanvas.width; x += sz) {
                    ctx.fillStyle = ((x / sz + y / sz) % 2 === 0) ? '#e2e8f0' : '#f8fafc';
                    ctx.fillRect(x, y, sz, sz);
                }
            }
        }

        const strokeBuf = document.createElement('canvas');
        for (const layer of state.layers) {
            if (!layer.visible) continue;
            const layerBuf = renderLayerToOffscreen(layer, true);
            const fx = layer.fx || {};
            ctx.save();
            ctx.globalAlpha = clamp(layer.opacity ?? 1, 0, 1);
            if (fx.stroke && (fx.strokeWidth || 0) > 0) {
                strokeBuf.width = state.width;
                strokeBuf.height = state.height;
                const sctx = strokeBuf.getContext('2d');
                sctx.clearRect(0, 0, state.width, state.height);
                sctx.drawImage(layerBuf, 0, 0);
                sctx.globalCompositeOperation = 'source-in';
                sctx.fillStyle = fx.strokeColor || '#ffffff';
                sctx.fillRect(0, 0, state.width, state.height);
                sctx.globalCompositeOperation = 'source-over';
                const sw = clamp(Number(fx.strokeWidth) || 3, 1, 14);
                const offsets = [[-sw, 0], [sw, 0], [0, -sw], [0, sw], [-sw * 0.7, -sw * 0.7], [sw * 0.7, -sw * 0.7], [-sw * 0.7, sw * 0.7], [sw * 0.7, sw * 0.7]];
                for (const [ox, oy] of offsets) {
                    ctx.drawImage(strokeBuf, ox, oy);
                }
            }
            if (fx.glow) {
                ctx.save();
                ctx.shadowColor = fx.glowColor || '#f97316';
                ctx.shadowBlur = clamp(Number(fx.glowBlur) || 14, 2, 48);
                ctx.shadowOffsetX = 0;
                ctx.shadowOffsetY = 0;
                ctx.drawImage(layerBuf, 0, 0);
                ctx.restore();
            }
            if (fx.shadow) {
                ctx.save();
                ctx.shadowColor = fx.shadowColor || '#000000';
                ctx.shadowBlur = clamp(Number(fx.shadowBlur) || 12, 1, 48);
                ctx.shadowOffsetX = 0;
                ctx.shadowOffsetY = 4;
                ctx.drawImage(layerBuf, 0, 0);
                ctx.restore();
            }
            ctx.drawImage(layerBuf, 0, 0);
            ctx.restore();
        }

        if (!includeOverlays) return;

        // Selection bounding box & resize handle for Move tool
        if (state.selectedItemId) {
            const found = findItemById(state.selectedItemId);
            if (found && found.layer.visible) {
                const b = itemBounds(found.item);
                if (b) {
                    ctx.save();
                    ctx.strokeStyle = '#f97316';
                    ctx.lineWidth = 1.5;
                    ctx.setLineDash([5, 4]);
                    ctx.strokeRect(b.x, b.y, b.w, b.h);
                    ctx.setLineDash([]);
                    if (found.item.type !== 'pen' && found.item.type !== 'eraser' && found.item.type !== 'text') {
                        ctx.fillStyle = '#ffffff';
                        ctx.strokeStyle = '#f97316';
                        ctx.lineWidth = 2;
                        ctx.fillRect(b.x + b.w - 5, b.y + b.h - 5, 10, 10);
                        ctx.strokeRect(b.x + b.w - 5, b.y + b.h - 5, 10, 10);
                    }
                    ctx.restore();
                }
            }
        }

        // Marquee marching-ants rectangle
        if (state.marquee) {
            const m = normalizedRect(state.marquee);
            ctx.save();
            ctx.fillStyle = 'rgba(56, 189, 248, 0.08)';
            ctx.fillRect(m.x, m.y, m.w, m.h);
            ctx.strokeStyle = '#0f172a';
            ctx.lineWidth = 1.5;
            ctx.setLineDash([6, 4]);
            ctx.strokeRect(m.x, m.y, m.w, m.h);
            ctx.strokeStyle = '#38bdf8';
            ctx.lineDashOffset = 5;
            ctx.strokeRect(m.x, m.y, m.w, m.h);
            ctx.restore();
        }
    }

    function render() {
        renderComposite(canvas, { includeOverlays: true });
    }

    function normalizedRect(r) {
        const x = Math.min(r.x, r.x2);
        const y = Math.min(r.y, r.y2);
        return { x, y, w: Math.abs(r.x2 - r.x), h: Math.abs(r.y2 - r.y) };
    }

    function findItemById(id) {
        for (let li = state.layers.length - 1; li >= 0; li--) {
            const layer = state.layers[li];
            const item = layer.items.find((it) => it.id === id);
            if (item) return { layer, item };
        }
        return null;
    }

    function hitTestItem(px, py) {
        for (let li = state.layers.length - 1; li >= 0; li--) {
            const layer = state.layers[li];
            if (!layer.visible || layer.locked) continue;
            for (let ii = layer.items.length - 1; ii >= 0; ii--) {
                const item = layer.items[ii];
                if (item.type === 'eraser' || item.type === 'erase_rect') continue;
                if (pointInBounds(px, py, itemBounds(item), 8)) {
                    return { layer, item };
                }
            }
        }
        return null;
    }

    function hitResizeHandle(px, py) {
        if (!state.selectedItemId) return false;
        const found = findItemById(state.selectedItemId);
        if (!found || found.layer.locked) return false;
        if (found.item.type === 'pen' || found.item.type === 'eraser' || found.item.type === 'text') return false;
        const b = itemBounds(found.item);
        if (!b) return false;
        return Math.abs(px - (b.x + b.w)) <= 12 && Math.abs(py - (b.y + b.h)) <= 12;
    }

    function canvasPoint(event) {
        const rect = canvas.getBoundingClientRect();
        return [
            ((event.clientX - rect.left) * canvas.width) / rect.width,
            ((event.clientY - rect.top) * canvas.height) / rect.height,
        ];
    }

    // ---- Inline text editor (zero window.prompt) ----
    let pendingTextPos = null;
    let editingTextItemId = null;
    let inlineTextOpenedAt = 0;

    function openInlineText(cx, cy, clientX, clientY, existingItem = null) {
        if (!textOverlay || !stage) return;
        pendingTextPos = { x: cx, y: cy };
        editingTextItemId = existingItem ? existingItem.id : null;
        inlineTextOpenedAt = performance.now();
        const sRect = stage.getBoundingClientRect();
        const left = clamp(clientX - sRect.left, 12, Math.max(12, sRect.width - 210));
        const top = clamp(clientY - sRect.top - 14, 12, Math.max(12, sRect.height - 64));
        const fontKey = existingItem ? (existingItem.fontKey || 'sans') : state.fontKey;
        const fontSize = existingItem ? (existingItem.fontSize || 22) : state.fontSize;
        const bold = existingItem ? Boolean(existingItem.bold) : state.fontBold;
        const color = existingItem ? (existingItem.color || state.fgColor) : state.fgColor;
        textOverlay.style.left = `${left}px`;
        textOverlay.style.top = `${top}px`;
        textOverlay.style.fontFamily = FONT_FAMILIES[fontKey] || FONT_FAMILIES.sans;
        textOverlay.style.fontSize = `${clamp(Math.round(fontSize * 0.78), 13, 28)}px`;
        textOverlay.style.fontWeight = bold ? '700' : '500';
        textOverlay.style.color = color;
        textOverlay.value = existingItem ? String(existingItem.text || '') : '';
        textOverlay.classList.remove('hidden');
        requestAnimationFrame(() => {
            textOverlay.focus();
            if (existingItem) textOverlay.select();
        });
    }

    function commitInlineText() {
        if (!textOverlay || textOverlay.classList.contains('hidden')) return;
        const val = textOverlay.value.trim();
        const pos = pendingTextPos;
        const editId = editingTextItemId;
        pendingTextPos = null;
        editingTextItemId = null;
        textOverlay.classList.add('hidden');
        textOverlay.value = '';
        if (!val || !pos) return;
        if (editId) {
            const found = findItemById(editId);
            if (found && !found.layer.locked) {
                found.item.text = val;
                if (found.layer.kind === 'text') {
                    found.layer.name = val.split('\n')[0].slice(0, 24) || 'Text';
                }
                state.selectedItemId = found.item.id;
                pushHistory();
                renderLayersPanel();
                syncContextualOptions();
                render();
            }
            return;
        }
        const label = val.split('\n')[0].slice(0, 24) || 'Text';
        const textLayer = createEmptyLayer(label, 'text');
        const item = {
            id: uid('txt'),
            type: 'text',
            text: val,
            x: pos.x,
            y: pos.y + state.fontSize * 0.35,
            color: state.fgColor,
            fontKey: state.fontKey,
            fontSize: state.fontSize,
            bold: state.fontBold,
            opacity: state.brushOpacity,
        };
        textLayer.items.push(item);
        state.layers.push(textLayer);
        state.activeLayerId = textLayer.id;
        state.selectedItemId = item.id;
        pushHistory();
        renderLayersPanel();
        syncContextualOptions();
        render();
    }

    // ---- Image import & Cmd+V paste ----
    function addImageFromFile(file) {
        if (!file || !file.type.startsWith('image/')) return;
        const reader = new FileReader();
        reader.onload = () => {
            const img = new Image();
            img.onload = () => {
                const maxW = state.width * 0.78;
                const maxH = state.height * 0.78;
                const scale = Math.min(1, maxW / img.naturalWidth, maxH / img.naturalHeight);
                const w = Math.max(32, Math.round(img.naturalWidth * scale));
                const h = Math.max(32, Math.round(img.naturalHeight * scale));
                const imageId = uid('img');
                imageCache.set(imageId, img);
                const imgLayer = createEmptyLayer(file.name ? file.name.replace(/\.[^.]+$/, '').slice(0, 22) : `Image ${state.layers.length + 1}`, 'image');
                const item = {
                    id: uid('imgitem'),
                    type: 'image',
                    imageId,
                    x: Math.round((state.width - w) / 2),
                    y: Math.round((state.height - h) / 2),
                    w,
                    h,
                    opacity: 1,
                };
                imgLayer.items.push(item);
                state.layers.push(imgLayer);
                state.activeLayerId = imgLayer.id;
                state.selectedItemId = item.id;
                setTool('move');
                pushHistory();
                renderLayersPanel();
                render();
                toast?.('Image placed on a new layer. Drag to move or resize.');
            };
            img.src = String(reader.result || '');
        };
        reader.readAsDataURL(file);
    }

    // ---- Layers panel rendering ----
    function renderLayersPanel() {
        if (!layersList) return;
        const active = activeLayer();
        if (layerOpacityInput && active) {
            layerOpacityInput.value = String(Math.round((active.opacity ?? 1) * 100));
            layerOpacityInput.disabled = Boolean(active.locked);
            if (layerOpacityVal) layerOpacityVal.textContent = `${layerOpacityInput.value}%`;
        }

        const rows = [];
        // Top-most layer displayed first (Photoshop convention)
        for (let i = state.layers.length - 1; i >= 0; i--) {
            const layer = state.layers[i];
            const isActive = layer.id === state.activeLayerId;
            const opPct = Math.round(clamp(layer.opacity ?? 1, 0, 1) * 100);
            const badge = opPct < 100 ? `${opPct}%` : `${layer.items.length}`;
            const hasFx = Boolean(layer.fx && (layer.fx.shadow || layer.fx.glow || layer.fx.stroke));
            rows.push(
                `<div class="vp-layer-row${isActive ? ' active' : ''}${layer.visible ? '' : ' is-hidden'}${layer.locked ? ' is-locked' : ''}" draggable="true" data-vp-layer-id="${layer.id}">` +
                    `<button type="button" class="vp-layer-eye" data-vp-layer-vis="${layer.id}" title="${layer.visible ? 'Hide layer' : 'Show layer'}" aria-label="${layer.visible ? 'Hide layer' : 'Show layer'}">` +
                        (layer.visible
                            ? '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M1.5 8s2.5-4.5 6.5-4.5S14.5 8 14.5 8s-2.5 4.5-6.5 4.5S1.5 8 1.5 8z"/><circle cx="8" cy="8" r="2"/></svg>'
                            : '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 2l12 12M6.5 3.7A6.7 6.7 0 0 1 8 3.5c4 0 6.5 4.5 6.5 4.5a11 11 0 0 1-2.1 2.5M4.1 5.6A11 11 0 0 0 1.5 8s2.5 4.5 6.5 4.5c1.1 0 2.1-.3 3-.8"/></svg>') +
                    '</button>' +
                    `<span class="vp-layer-name" data-vp-layer-rename="${layer.id}" title="Double-click or right-click to rename">${escapeHtml(layer.name)}</span>` +
                    (hasFx ? '<span class="vp-layer-fx-pill" title="Layer effects active">fx</span>' : '') +
                    `<span class="vp-layer-count">${badge}</span>` +
                    `<button type="button" class="vp-layer-lock${layer.locked ? ' locked' : ''}" data-vp-layer-lock="${layer.id}" title="${layer.locked ? 'Unlock layer' : 'Lock layer'}" aria-label="${layer.locked ? 'Unlock layer' : 'Lock layer'}">` +
                        '<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="3.5" y="7" width="9" height="6.5" rx="1.5"/><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2"/></svg>' +
                    '</button>' +
                '</div>'
            );
        }

        // Canvas background row pinned at bottom
        rows.push(
            `<div class="vp-layer-row vp-layer-bg${state.bgTransparent ? ' is-hidden' : ''}">` +
                `<button type="button" class="vp-bg-chip" data-vp-bg-color title="Click to change canvas background color" aria-label="Change canvas background color" style="background:${state.bgTransparent ? 'repeating-conic-gradient(#cbd5e1 0% 25%, #ffffff 0% 50%) 50% / 8px 8px' : state.bgColor}"></button>` +
                '<span class="vp-layer-name">Canvas bg</span>' +
                `<button type="button" class="vp-bg-mode-btn" data-vp-bg-toggle title="${state.bgTransparent ? 'Switch to solid background' : 'Switch to transparent background'}">${state.bgTransparent ? 'Transparent' : 'Solid'}</button>` +
            '</div>'
        );

        layersList.innerHTML = rows.join('');
    }

    function escapeHtml(text) {
        return String(text || '').replace(/[&<>"']/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
    }

    // ---- Export helpers (PNG & real multi-layer PSD) ----
    function buildCleanCanvas() {
        const clean = document.createElement('canvas');
        clean.width = state.width;
        clean.height = state.height;
        renderComposite(clean, { includeOverlays: false });
        return clean;
    }

    function downloadBlob(blob, filename) {
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = filename;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1500);
    }

    function exportPngDownload() {
        const clean = buildCleanCanvas();
        clean.toBlob((blob) => {
            if (!blob) return toast?.('Could not export PNG.', 'error');
            const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-');
            downloadBlob(blob, `visual-plan-${stamp}.png`);
            toast?.('Saved visual plan as PNG.');
        }, 'image/png');
    }

    function exportPsdDownload() {
        try {
            const clean = buildCleanCanvas();
            const compRgba = clean.getContext('2d').getImageData(0, 0, state.width, state.height).data;
            const psdLayers = [];

            // Background layer at bottom
            const bgCanvas = document.createElement('canvas');
            bgCanvas.width = state.width;
            bgCanvas.height = state.height;
            const bgCtx = bgCanvas.getContext('2d');
            if (!state.bgTransparent) {
                bgCtx.fillStyle = state.bgColor;
                bgCtx.fillRect(0, 0, state.width, state.height);
            }
            psdLayers.push({
                name: 'Background',
                visible: !state.bgTransparent,
                opacity: 1,
                rgba: bgCtx.getImageData(0, 0, state.width, state.height).data,
            });

            // Each user layer bottom-to-top
            for (const layer of state.layers) {
                const buf = renderLayerToOffscreen(layer, false);
                const rgba = buf.getContext('2d').getImageData(0, 0, state.width, state.height).data;
                psdLayers.push({
                    name: layer.name,
                    visible: layer.visible,
                    opacity: layer.opacity,
                    rgba,
                });
            }

            const blob = encodePsdBlob(state.width, state.height, psdLayers, compRgba);
            const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-');
            downloadBlob(blob, `visual-plan-${stamp}.psd`);
            toast?.(`Exported ${psdLayers.length}-layer Photoshop (.psd) file.`);
        } catch (err) {
            toast?.(`PSD export failed: ${err?.message || err}`, 'error');
        }
    }

    function applyZoom(nextZoom) {
        state.zoom = clamp(Number(nextZoom) || 1, 0.35, 2.5);
        canvas.style.transform = state.zoom === 1 ? '' : `scale(${state.zoom})`;
        if (zoomLabel) zoomLabel.textContent = `${Math.round(state.zoom * 100)}%`;
    }

    // ---- Delete selected item or marquee contents ----
    function deleteSelection() {
        if (state.selectedItemId) {
            const found = findItemById(state.selectedItemId);
            if (found && !found.layer.locked) {
                found.layer.items = found.layer.items.filter((it) => it.id !== state.selectedItemId);
                state.selectedItemId = null;
                pushHistory();
                renderLayersPanel();
                render();
                return true;
            }
        }
        if (state.marquee) {
            const layer = activeLayer();
            if (layer && !layer.locked) {
                const m = normalizedRect(state.marquee);
                if (m.w > 2 && m.h > 2) {
                    layer.items.push({ id: uid('er'), type: 'erase_rect', x: m.x, y: m.y, x2: m.x + m.w, y2: m.y + m.h, opacity: 1 });
                    state.marquee = null;
                    pushHistory();
                    render();
                    return true;
                }
            }
        }
        return false;
    }

    // ---- Bind events ----
    dialog.querySelectorAll('[data-vp-tool]').forEach((btn) => {
        btn.addEventListener('click', () => setTool(btn.dataset.vpTool));
    });

    dialog.querySelectorAll('[data-vp-brush-preset]').forEach((btn) => {
        btn.addEventListener('click', () => {
            const key = btn.dataset.vpBrushPreset;
            const preset = BRUSH_PRESETS[key];
            if (!preset) return;
            state.brushPreset = key;
            state.brushSize = preset.size;
            state.brushOpacity = preset.opacity;
            state.brushSoft = Boolean(preset.soft);
            if (sizeInput) sizeInput.value = String(preset.size);
            if (sizeValue) sizeValue.textContent = `${preset.size}px`;
            if (opacityInput) opacityInput.value = String(Math.round(preset.opacity * 100));
            if (opacityValue) opacityValue.textContent = `${Math.round(preset.opacity * 100)}%`;
            dialog.querySelectorAll('[data-vp-brush-preset]').forEach((b) => {
                b.setAttribute('aria-pressed', String(b.dataset.vpBrushPreset === key));
            });
        });
    });

    undoBtn?.addEventListener('click', undo);
    redoBtn?.addEventListener('click', redo);

    dialog.querySelector('[data-vp-clear]')?.addEventListener('click', () => {
        const layer = activeLayer();
        if (!layer || layer.locked) return;
        layer.items = [];
        state.selectedItemId = null;
        state.marquee = null;
        pushHistory();
        renderLayersPanel();
        render();
    });

    // Swatches
    fgSwatch?.addEventListener('click', () => fgPicker?.click());
    bgSwatch?.addEventListener('click', () => bgPicker?.click());
    fgPicker?.addEventListener('input', () => {
        state.fgColor = fgPicker.value;
        syncSwatches();
        const selected = state.selectedItemId ? findItemById(state.selectedItemId) : null;
        if (selected && !selected.layer.locked) {
            selected.item.color = state.fgColor;
            render();
        }
    });
    fgPicker?.addEventListener('change', () => {
        if (state.selectedItemId) pushHistory();
    });
    bgPicker?.addEventListener('input', () => {
        state.bgColor = bgPicker.value;
        state.bgTransparent = false;
        syncSwatches();
        renderLayersPanel();
        render();
    });
    bgPicker?.addEventListener('change', () => pushHistory());

    dialog.querySelector('#vp-swap-colors')?.addEventListener('click', () => {
        const prev = state.fgColor;
        state.fgColor = state.bgColor;
        state.bgColor = prev;
        state.bgTransparent = false;
        syncSwatches();
        renderLayersPanel();
        render();
    });
    dialog.querySelector('#vp-reset-colors')?.addEventListener('click', () => {
        state.fgColor = '#1b2140';
        state.bgColor = '#ffffff';
        state.bgTransparent = false;
        syncSwatches();
        renderLayersPanel();
        render();
    });

    // Top contextual bar controls
    function applyToSelected(mutator, recordHistory = false) {
        if (!state.selectedItemId) return false;
        const found = findItemById(state.selectedItemId);
        if (!found || found.layer.locked) return false;
        mutator(found.item, found.layer);
        if (recordHistory) pushHistory();
        render();
        return true;
    }

    sizeInput?.addEventListener('input', () => {
        state.brushSize = Number(sizeInput.value) || 3;
        if (sizeValue) sizeValue.textContent = `${state.brushSize}px`;
        applyToSelected((it) => { it.size = state.brushSize; });
    });
    sizeInput?.addEventListener('change', () => {
        if (state.selectedItemId) pushHistory();
    });
    opacityInput?.addEventListener('input', () => {
        const raw = Number(opacityInput.value);
        state.brushOpacity = clamp((Number.isFinite(raw) ? raw : 100) / 100, 0.1, 1);
        if (opacityValue) opacityValue.textContent = `${Math.round(state.brushOpacity * 100)}%`;
        applyToSelected((it) => { it.opacity = state.brushOpacity; });
    });
    opacityInput?.addEventListener('change', () => {
        if (state.selectedItemId) pushHistory();
    });
    fillCheck?.addEventListener('change', () => {
        state.shapeFill = Boolean(fillCheck.checked);
        applyToSelected((it) => {
            if (it.type === 'rect' || it.type === 'frame') {
                it.fillColor = state.shapeFill ? state.fgColor : (it.type === 'frame' ? 'rgba(255,255,255,0.92)' : '');
            }
        }, true);
    });
    shapeSelect?.addEventListener('change', () => {
        state.shapeVariant = shapeSelect.value || 'rect';
        applyToSelected((it) => {
            if (it.type === 'rect') it.shape = state.shapeVariant;
        }, true);
    });
    fontSelect?.addEventListener('change', () => {
        state.fontKey = fontSelect.value || 'sans';
        applyToSelected((it) => {
            if (it.type === 'text') it.fontKey = state.fontKey;
        }, true);
    });
    fontSizeInput?.addEventListener('input', () => {
        state.fontSize = clamp(Number(fontSizeInput.value) || 22, 10, 96);
        applyToSelected((it) => {
            if (it.type === 'text') it.fontSize = state.fontSize;
        });
    });
    fontSizeInput?.addEventListener('change', () => {
        if (state.selectedItemId) pushHistory();
    });
    fontBoldBtn?.addEventListener('click', () => {
        state.fontBold = !state.fontBold;
        fontBoldBtn.setAttribute('aria-pressed', String(state.fontBold));
        applyToSelected((it) => {
            if (it.type === 'text') it.bold = state.fontBold;
        }, true);
    });

    // Canvas resize
    canvasPreset?.addEventListener('change', () => {
        const val = canvasPreset.value;
        if (!val || val === 'custom') return;
        const [w, h] = val.split('x').map(Number);
        if (w >= 200 && h >= 200) {
            state.width = w;
            state.height = h;
            canvas.width = w;
            canvas.height = h;
            syncCanvasSizeInputs();
            pushHistory();
            render();
        }
    });
    dialog.querySelector('#vp-canvas-apply')?.addEventListener('click', () => {
        const w = clamp(Number(canvasWInput?.value) || state.width, 240, 2400);
        const h = clamp(Number(canvasHInput?.value) || state.height, 240, 1800);
        state.width = w;
        state.height = h;
        canvas.width = w;
        canvas.height = h;
        syncCanvasSizeInputs();
        pushHistory();
        render();
    });

    // Zoom
    dialog.querySelector('#vp-zoom-out')?.addEventListener('click', () => applyZoom(state.zoom - 0.15));
    dialog.querySelector('#vp-zoom-in')?.addEventListener('click', () => applyZoom(state.zoom + 0.15));
    dialog.querySelector('#vp-zoom-fit')?.addEventListener('click', () => applyZoom(1));

    // Draggable left tool rail (drag grip to undock/move; double-click to dock back)
    if (rail && railGrip) {
        let railDrag = null;
        railGrip.addEventListener('pointerdown', (e) => {
            e.preventDefault();
            const ws = dialog.querySelector('.vp-workspace');
            if (!ws) return;
            const wsRect = ws.getBoundingClientRect();
            const rRect = rail.getBoundingClientRect();
            rail.classList.add('is-floating');
            rail.style.left = `${rRect.left - wsRect.left}px`;
            rail.style.top = `${rRect.top - wsRect.top}px`;
            railDrag = { offsetX: e.clientX - rRect.left, offsetY: e.clientY - rRect.top, wsRect };
            railGrip.setPointerCapture?.(e.pointerId);
        });
        railGrip.addEventListener('pointermove', (e) => {
            if (!railDrag) return;
            const left = clamp(e.clientX - railDrag.wsRect.left - railDrag.offsetX, 4, Math.max(4, railDrag.wsRect.width - 52));
            const top = clamp(e.clientY - railDrag.wsRect.top - railDrag.offsetY, 4, Math.max(4, railDrag.wsRect.height - 120));
            rail.style.left = `${left}px`;
            rail.style.top = `${top}px`;
        });
        const endRailDrag = () => { railDrag = null; };
        railGrip.addEventListener('pointerup', endRailDrag);
        railGrip.addEventListener('pointercancel', endRailDrag);
        railGrip.addEventListener('dblclick', () => {
            rail.classList.remove('is-floating');
            rail.style.left = '';
            rail.style.top = '';
        });
    }

    // Layers panel actions
    dialog.querySelector('#vp-layers-toggle')?.addEventListener('click', () => {
        dialog.querySelector('.vp-layers-panel')?.classList.toggle('is-open-mobile');
    });
    dialog.querySelector('#vp-layer-add')?.addEventListener('click', () => {
        const layer = createEmptyLayer(`Layer ${state.layers.length + 1}`);
        state.layers.push(layer);
        state.activeLayerId = layer.id;
        pushHistory();
        renderLayersPanel();
        render();
    });
    dialog.querySelector('#vp-layer-dup')?.addEventListener('click', () => {
        const src = activeLayer();
        if (!src) return;
        const copy = {
            ...src,
            id: uid('layer'),
            name: `${src.name} copy`,
            items: src.items.map((it) => {
                const c = cloneItem(it);
                c.id = uid('item');
                translateItem(c, 16, 16);
                return c;
            }),
        };
        const idx = state.layers.indexOf(src);
        state.layers.splice(idx + 1, 0, copy);
        state.activeLayerId = copy.id;
        pushHistory();
        renderLayersPanel();
        render();
    });
    dialog.querySelector('#vp-layer-up')?.addEventListener('click', () => {
        const idx = state.layers.findIndex((l) => l.id === state.activeLayerId);
        if (idx < 0 || idx >= state.layers.length - 1) return;
        [state.layers[idx], state.layers[idx + 1]] = [state.layers[idx + 1], state.layers[idx]];
        pushHistory();
        renderLayersPanel();
        render();
    });
    dialog.querySelector('#vp-layer-down')?.addEventListener('click', () => {
        const idx = state.layers.findIndex((l) => l.id === state.activeLayerId);
        if (idx <= 0) return;
        [state.layers[idx], state.layers[idx - 1]] = [state.layers[idx - 1], state.layers[idx]];
        pushHistory();
        renderLayersPanel();
        render();
    });
    dialog.querySelector('#vp-layer-del')?.addEventListener('click', () => {
        if (state.layers.length <= 1) {
            state.layers[0].items = [];
            state.selectedItemId = null;
            pushHistory();
            renderLayersPanel();
            render();
            return;
        }
        const idx = state.layers.findIndex((l) => l.id === state.activeLayerId);
        if (idx < 0) return;
        state.layers.splice(idx, 1);
        state.activeLayerId = state.layers[Math.max(0, idx - 1)].id;
        state.selectedItemId = null;
        pushHistory();
        renderLayersPanel();
        render();
    });
    layerOpacityInput?.addEventListener('input', () => {
        const layer = activeLayer();
        if (!layer) return;
        const raw = Number(layerOpacityInput.value);
        layer.opacity = clamp((Number.isFinite(raw) ? raw : 100) / 100, 0, 1);
        if (layerOpacityVal) layerOpacityVal.textContent = `${Math.round(layer.opacity * 100)}%`;
        renderLayersPanel();
        render();
    });
    layerOpacityInput?.addEventListener('change', () => pushHistory());

    layersList?.addEventListener('click', (event) => {
        const bgColorBtn = event.target.closest('[data-vp-bg-color]');
        if (bgColorBtn) {
            bgPicker?.click();
            return;
        }
        const bgToggle = event.target.closest('[data-vp-bg-toggle]');
        if (bgToggle) {
            state.bgTransparent = !state.bgTransparent;
            syncSwatches();
            pushHistory();
            renderLayersPanel();
            render();
            return;
        }
        const visBtn = event.target.closest('[data-vp-layer-vis]');
        if (visBtn) {
            const l = state.layers.find((x) => x.id === visBtn.dataset.vpLayerVis);
            if (l) {
                l.visible = !l.visible;
                pushHistory();
                renderLayersPanel();
                render();
            }
            return;
        }
        const lockBtn = event.target.closest('[data-vp-layer-lock]');
        if (lockBtn) {
            const l = state.layers.find((x) => x.id === lockBtn.dataset.vpLayerLock);
            if (l) {
                l.locked = !l.locked;
                if (l.locked && state.selectedItemId && l.items.some((it) => it.id === state.selectedItemId)) {
                    state.selectedItemId = null;
                }
                renderLayersPanel();
                syncContextualOptions();
                render();
            }
            return;
        }
        const row = event.target.closest('[data-vp-layer-id]');
        if (row) {
            state.activeLayerId = row.dataset.vpLayerId;
            const layer = activeLayer();
            if (layer && !layer.locked && layer.items.length === 1) {
                state.selectedItemId = layer.items[0].id;
            } else {
                state.selectedItemId = null;
            }
            syncFxPanel();
            renderLayersPanel();
            syncContextualOptions();
            render();
        }
    });

    function startLayerRename(layerId) {
        const l = state.layers.find((x) => x.id === layerId);
        if (!l) return;
        const nameEl = layersList?.querySelector(`[data-vp-layer-rename="${layerId}"]`);
        if (!nameEl) return;
        const input = document.createElement('input');
        input.type = 'text';
        input.className = 'vp-layer-rename-input';
        input.value = l.name;
        nameEl.replaceWith(input);
        input.focus();
        input.select();
        const done = () => {
            const next = input.value.trim();
            if (next) {
                l.name = next.slice(0, 28);
                if (l.kind === 'frame' && l.items[0]?.type === 'frame') {
                    l.items[0].label = l.name;
                }
                pushHistory();
            }
            renderLayersPanel();
            render();
        };
        input.addEventListener('blur', done);
        input.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') input.blur();
            if (e.key === 'Escape') renderLayersPanel();
        });
    }

    // Layer Effects panel sync & events
    function syncFxPanel() {
        const l = activeLayer();
        if (!l || !fxPanel) return;
        const fx = l.fx || (l.fx = { shadow: false, shadowBlur: 12, shadowColor: '#000000', glow: false, glowBlur: 14, glowColor: '#f97316', stroke: false, strokeWidth: 3, strokeColor: '#ffffff' });
        if (fxShadowCheck) fxShadowCheck.checked = Boolean(fx.shadow);
        if (fxShadowBlur) fxShadowBlur.value = String(fx.shadowBlur ?? 12);
        if (fxShadowColor) fxShadowColor.value = fx.shadowColor || '#000000';
        if (fxGlowCheck) fxGlowCheck.checked = Boolean(fx.glow);
        if (fxGlowBlur) fxGlowBlur.value = String(fx.glowBlur ?? 14);
        if (fxGlowColor) fxGlowColor.value = fx.glowColor || '#f97316';
        if (fxStrokeCheck) fxStrokeCheck.checked = Boolean(fx.stroke);
        if (fxStrokeW) fxStrokeW.value = String(fx.strokeWidth ?? 3);
        if (fxStrokeColor) fxStrokeColor.value = fx.strokeColor || '#ffffff';
    }

    function updateActiveLayerFx(mutator, record = false) {
        const l = activeLayer();
        if (!l || l.locked) return;
        if (!l.fx) l.fx = { shadow: false, shadowBlur: 12, shadowColor: '#000000', glow: false, glowBlur: 14, glowColor: '#f97316', stroke: false, strokeWidth: 3, strokeColor: '#ffffff' };
        mutator(l.fx);
        if (record) pushHistory();
        renderLayersPanel();
        render();
    }

    fxShadowCheck?.addEventListener('change', () => updateActiveLayerFx((fx) => { fx.shadow = fxShadowCheck.checked; }, true));
    fxShadowBlur?.addEventListener('input', () => updateActiveLayerFx((fx) => { fx.shadowBlur = Number(fxShadowBlur.value) || 12; }));
    fxShadowBlur?.addEventListener('change', () => pushHistory());
    fxShadowColor?.addEventListener('input', () => updateActiveLayerFx((fx) => { fx.shadowColor = fxShadowColor.value; }));
    fxShadowColor?.addEventListener('change', () => pushHistory());

    fxGlowCheck?.addEventListener('change', () => updateActiveLayerFx((fx) => { fx.glow = fxGlowCheck.checked; }, true));
    fxGlowBlur?.addEventListener('input', () => updateActiveLayerFx((fx) => { fx.glowBlur = Number(fxGlowBlur.value) || 14; }));
    fxGlowBlur?.addEventListener('change', () => pushHistory());
    fxGlowColor?.addEventListener('input', () => updateActiveLayerFx((fx) => { fx.glowColor = fxGlowColor.value; }));
    fxGlowColor?.addEventListener('change', () => pushHistory());

    fxStrokeCheck?.addEventListener('change', () => updateActiveLayerFx((fx) => { fx.stroke = fxStrokeCheck.checked; }, true));
    fxStrokeW?.addEventListener('input', () => updateActiveLayerFx((fx) => { fx.strokeWidth = Number(fxStrokeW.value) || 3; }));
    fxStrokeW?.addEventListener('change', () => pushHistory());
    fxStrokeColor?.addEventListener('input', () => updateActiveLayerFx((fx) => { fx.strokeColor = fxStrokeColor.value; }));
    fxStrokeColor?.addEventListener('change', () => pushHistory());

    dialog.querySelector('#vp-fx-close')?.addEventListener('click', () => {
        fxPanel?.classList.add('hidden');
    });

    // Right-click context menu for layers & canvas items
    let ctxLayerId = null;
    function closeLayerCtxMenu() {
        layerCtxMenu?.classList.add('hidden');
        ctxLayerId = null;
    }
    function openLayerCtxMenu(layerId, clientX, clientY) {
        if (!layerCtxMenu) return;
        const l = state.layers.find((x) => x.id === layerId);
        if (!l) return;
        ctxLayerId = layerId;
        state.activeLayerId = layerId;
        renderLayersPanel();
        const lockItem = layerCtxMenu.querySelector('[data-vp-ctx="lock"]');
        if (lockItem) lockItem.textContent = l.locked ? 'Unlock' : 'Lock';
        layerCtxMenu.classList.remove('hidden');
        const mw = layerCtxMenu.offsetWidth || 200;
        const mh = layerCtxMenu.offsetHeight || 160;
        const left = clamp(clientX, 8, Math.max(8, window.innerWidth - mw - 8));
        const top = clamp(clientY, 8, Math.max(8, window.innerHeight - mh - 8));
        layerCtxMenu.style.left = `${left}px`;
        layerCtxMenu.style.top = `${top}px`;
    }

    layersList?.addEventListener('contextmenu', (event) => {
        const row = event.target.closest('[data-vp-layer-id]');
        if (!row) return;
        event.preventDefault();
        openLayerCtxMenu(row.dataset.vpLayerId, event.clientX, event.clientY);
    });

    canvas.addEventListener('contextmenu', (event) => {
        const [x, y] = canvasPoint(event);
        const hit = hitTestItem(x, y);
        if (!hit) return;
        event.preventDefault();
        state.activeLayerId = hit.layer.id;
        state.selectedItemId = hit.item.id;
        openLayerCtxMenu(hit.layer.id, event.clientX, event.clientY);
    });

    layerCtxMenu?.addEventListener('click', (event) => {
        const btn = event.target.closest('[data-vp-ctx]');
        if (!btn || !ctxLayerId) return;
        const action = btn.dataset.vpCtx;
        const targetId = ctxLayerId;
        closeLayerCtxMenu();
        if (action === 'rename') {
            startLayerRename(targetId);
        } else if (action === 'duplicate') {
            state.activeLayerId = targetId;
            dialog.querySelector('#vp-layer-dup')?.click();
        } else if (action === 'fx') {
            state.activeLayerId = targetId;
            syncFxPanel();
            fxPanel?.classList.remove('hidden');
        } else if (action === 'lock') {
            const l = state.layers.find((x) => x.id === targetId);
            if (l) {
                l.locked = !l.locked;
                if (l.locked && state.selectedItemId && l.items.some((it) => it.id === state.selectedItemId)) {
                    state.selectedItemId = null;
                }
                renderLayersPanel();
                syncContextualOptions();
                render();
            }
        } else if (action === 'delete') {
            state.activeLayerId = targetId;
            dialog.querySelector('#vp-layer-del')?.click();
        }
    });

    dialog.addEventListener('pointerdown', (event) => {
        if (layerCtxMenu && !layerCtxMenu.classList.contains('hidden') && !event.target.closest('#vp-layer-context-menu')) {
            closeLayerCtxMenu();
        }
    });

    // Drag-and-drop layer reordering
    let dragLayerId = null;
    layersList?.addEventListener('dragstart', (event) => {
        const row = event.target.closest('[data-vp-layer-id]');
        if (!row) return;
        dragLayerId = row.dataset.vpLayerId;
        row.classList.add('is-dragging');
        if (event.dataTransfer) {
            event.dataTransfer.effectAllowed = 'move';
            event.dataTransfer.setData('text/plain', dragLayerId);
        }
    });
    layersList?.addEventListener('dragover', (event) => {
        if (!dragLayerId) return;
        const row = event.target.closest('[data-vp-layer-id]');
        if (!row || row.dataset.vpLayerId === dragLayerId) return;
        event.preventDefault();
        layersList.querySelectorAll('.drag-over-top, .drag-over-bottom').forEach((n) => n.classList.remove('drag-over-top', 'drag-over-bottom'));
        const rect = row.getBoundingClientRect();
        const isTopHalf = event.clientY < rect.top + rect.height / 2;
        row.classList.add(isTopHalf ? 'drag-over-top' : 'drag-over-bottom');
    });
    layersList?.addEventListener('drop', (event) => {
        if (!dragLayerId) return;
        const row = event.target.closest('[data-vp-layer-id]');
        layersList.querySelectorAll('.drag-over-top, .drag-over-bottom, .is-dragging').forEach((n) => n.classList.remove('drag-over-top', 'drag-over-bottom', 'is-dragging'));
        if (!row || row.dataset.vpLayerId === dragLayerId) {
            dragLayerId = null;
            return;
        }
        event.preventDefault();
        const fromIdx = state.layers.findIndex((l) => l.id === dragLayerId);
        const toIdx = state.layers.findIndex((l) => l.id === row.dataset.vpLayerId);
        if (fromIdx >= 0 && toIdx >= 0 && fromIdx !== toIdx) {
            const rect = row.getBoundingClientRect();
            const isTopHalf = event.clientY < rect.top + rect.height / 2;
            const [moved] = state.layers.splice(fromIdx, 1);
            const targetIdx = state.layers.findIndex((l) => l.id === row.dataset.vpLayerId);
            // Display list is reversed (top = highest index), so dropping on top half inserts AFTER targetIdx
            const insertAt = isTopHalf ? targetIdx + 1 : targetIdx;
            state.layers.splice(insertAt, 0, moved);
            state.activeLayerId = moved.id;
            pushHistory();
            renderLayersPanel();
            render();
        }
        dragLayerId = null;
    });
    layersList?.addEventListener('dragend', () => {
        dragLayerId = null;
        layersList.querySelectorAll('.drag-over-top, .drag-over-bottom, .is-dragging').forEach((n) => n.classList.remove('drag-over-top', 'drag-over-bottom', 'is-dragging'));
    });

    layersList?.addEventListener('dblclick', (event) => {
        const nameEl = event.target.closest('[data-vp-layer-rename]');
        if (!nameEl) return;
        startLayerRename(nameEl.dataset.vpLayerRename);
    });

    // Inline text events
    textOverlay?.addEventListener('blur', () => {
        if (performance.now() - inlineTextOpenedAt < 120) return;
        commitInlineText();
    });
    textOverlay?.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            commitInlineText();
        } else if (e.key === 'Escape') {
            pendingTextPos = null;
            textOverlay.classList.add('hidden');
            textOverlay.value = '';
        }
    });

    fileInput?.addEventListener('change', () => {
        const f = fileInput.files?.[0];
        fileInput.value = '';
        if (f) addImageFromFile(f);
    });

    // Canvas pointer interactions
    canvas.addEventListener('pointerdown', (event) => {
        if (event.button !== 0) return;
        commitInlineText();
        const [x, y] = canvasPoint(event);
        const tool = state.tool;

        if (tool === 'eyedropper') {
            const clean = buildCleanCanvas();
            const px = clean.getContext('2d').getImageData(clamp(Math.floor(x), 0, state.width - 1), clamp(Math.floor(y), 0, state.height - 1), 1, 1).data;
            state.fgColor = hexFromRgb(px[0], px[1], px[2]);
            syncSwatches();
            toast?.(`Picked color ${state.fgColor}`);
            return;
        }

        if (tool === 'fill') {
            const hit = hitTestItem(x, y);
            if (hit && (hit.item.type === 'rect' || hit.item.type === 'frame')) {
                hit.item.fillColor = state.fgColor;
                state.activeLayerId = hit.layer.id;
                state.selectedItemId = hit.item.id;
            } else if (hit && (hit.item.type === 'text' || hit.item.type === 'arrow' || hit.item.type === 'pen')) {
                hit.item.color = state.fgColor;
                state.activeLayerId = hit.layer.id;
                state.selectedItemId = hit.item.id;
            } else {
                state.bgColor = state.fgColor;
                state.bgTransparent = false;
                syncSwatches();
            }
            pushHistory();
            renderLayersPanel();
            render();
            return;
        }

        if (tool === 'text') {
            event.preventDefault();
            const hit = hitTestItem(x, y);
            if (hit && hit.item.type === 'text') {
                state.activeLayerId = hit.layer.id;
                state.selectedItemId = hit.item.id;
                openInlineText(hit.item.x, hit.item.y, event.clientX, event.clientY, hit.item);
            } else {
                openInlineText(x, y, event.clientX, event.clientY);
            }
            return;
        }

        if (tool === 'move') {
            if (hitResizeHandle(x, y)) {
                const found = findItemById(state.selectedItemId);
                if (found.item.type !== 'image' && found.item.x2 !== undefined) {
                    const x1 = Math.min(found.item.x, found.item.x2);
                    const y1 = Math.min(found.item.y, found.item.y2);
                    const x2 = Math.max(found.item.x, found.item.x2);
                    const y2 = Math.max(found.item.y, found.item.y2);
                    found.item.x = x1;
                    found.item.y = y1;
                    found.item.x2 = x2;
                    found.item.y2 = y2;
                }
                state.dragMode = 'resize';
                state.dragStart = { x, y, item: found.item, orig: cloneItem(found.item) };
                canvas.setPointerCapture?.(event.pointerId);
                return;
            }
            const hit = hitTestItem(x, y);
            if (hit) {
                state.activeLayerId = hit.layer.id;
                state.selectedItemId = hit.item.id;
                state.dragMode = 'move';
                state.dragStart = { x, y, lastX: x, lastY: y, item: hit.item, moved: false };
                canvas.setPointerCapture?.(event.pointerId);
                renderLayersPanel();
                syncContextualOptions();
                render();
            } else {
                state.selectedItemId = null;
                syncContextualOptions();
                render();
            }
            return;
        }

        if (tool === 'marquee') {
            if (state.marquee && pointInBounds(x, y, normalizedRect(state.marquee), 0)) {
                const layer = activeLayer();
                const m = normalizedRect(state.marquee);
                const inside = layer && !layer.locked
                    ? layer.items.filter((it) => it.type !== 'eraser' && it.type !== 'erase_rect' && boundsIntersect(itemBounds(it), m))
                    : [];
                state.dragMode = 'marquee-move';
                state.dragStart = { lastX: x, lastY: y, items: inside, moved: false };
                canvas.setPointerCapture?.(event.pointerId);
                return;
            }
            state.marquee = { x, y, x2: x, y2: y };
            state.dragMode = 'marquee-draw';
            canvas.setPointerCapture?.(event.pointerId);
            render();
            return;
        }

        // Drawing tools: pen/eraser target sketch layer; frame/rect/arrow create their own layer on finish
        if (tool === 'pen') {
            ensureSketchLayer();
        }
        const layer = activeLayer();
        if (!layer || layer.locked) {
            toast?.('Active layer is locked. Unlock it or add a new layer.', 'error');
            return;
        }
        canvas.setPointerCapture?.(event.pointerId);
        if (tool === 'pen' || tool === 'eraser') {
            state.currentOp = {
                id: uid(tool),
                type: tool,
                points: [[x, y]],
                color: state.fgColor,
                size: tool === 'eraser' ? Math.max(12, state.brushSize * 3) : state.brushSize,
                opacity: tool === 'eraser' ? 1 : state.brushOpacity,
                soft: tool === 'pen' ? state.brushSoft : false,
            };
        } else if (tool === 'rect') {
            state.currentOp = {
                id: uid('shape'),
                type: 'rect',
                shape: state.shapeVariant,
                x, y, x2: x, y2: y,
                color: state.fgColor,
                fillColor: state.shapeFill ? state.bgColor : '',
                size: state.brushSize,
                opacity: state.brushOpacity,
            };
        } else if (tool === 'arrow') {
            state.currentOp = {
                id: uid('arrow'),
                type: 'arrow',
                head: true,
                x, y, x2: x, y2: y,
                color: state.fgColor,
                size: state.brushSize,
                opacity: state.brushOpacity,
            };
        } else if (tool === 'frame') {
            const frameCount = state.layers.reduce((n, l) => n + l.items.filter((i) => i.type === 'frame').length, 0);
            state.currentOp = {
                id: uid('frame'),
                type: 'frame',
                label: `Page ${frameCount + 1}`,
                x, y, x2: x, y2: y,
                color: '#f97316',
                fillColor: state.shapeFill ? state.bgColor : 'rgba(255,255,255,0.92)',
                size: 2.5,
                opacity: state.brushOpacity,
            };
        }
        render();
    });

    canvas.addEventListener('pointermove', (event) => {
        const [x, y] = canvasPoint(event);
        if (state.dragMode === 'move' && state.dragStart) {
            const dx = x - state.dragStart.lastX;
            const dy = y - state.dragStart.lastY;
            if (Math.abs(dx) > 0.2 || Math.abs(dy) > 0.2) {
                translateItem(state.dragStart.item, dx, dy);
                state.dragStart.lastX = x;
                state.dragStart.lastY = y;
                state.dragStart.moved = true;
                render();
            }
            return;
        }
        if (state.dragMode === 'resize' && state.dragStart) {
            const { item, orig } = state.dragStart;
            if (item.type === 'image') {
                item.w = Math.max(24, Math.round(x - orig.x));
                item.h = Math.max(24, Math.round(y - orig.y));
            } else {
                item.x2 = x;
                item.y2 = y;
            }
            state.dragStart.moved = true;
            render();
            return;
        }
        if (state.dragMode === 'marquee-draw' && state.marquee) {
            state.marquee.x2 = x;
            state.marquee.y2 = y;
            render();
            return;
        }
        if (state.dragMode === 'marquee-move' && state.dragStart && state.marquee) {
            const dx = x - state.dragStart.lastX;
            const dy = y - state.dragStart.lastY;
            state.marquee.x += dx;
            state.marquee.y += dy;
            state.marquee.x2 += dx;
            state.marquee.y2 += dy;
            state.dragStart.items.forEach((it) => translateItem(it, dx, dy));
            state.dragStart.lastX = x;
            state.dragStart.lastY = y;
            state.dragStart.moved = true;
            render();
            return;
        }
        if (state.currentOp) {
            if (state.currentOp.points) state.currentOp.points.push([x, y]);
            else {
                state.currentOp.x2 = x;
                state.currentOp.y2 = y;
            }
            render();
        }
    });

    const finishPointer = () => {
        if (state.dragMode) {
            const moved = Boolean(state.dragStart?.moved);
            if (state.dragMode === 'marquee-draw' && state.marquee) {
                const m = normalizedRect(state.marquee);
                if (m.w < 4 || m.h < 4) state.marquee = null;
            }
            state.dragMode = null;
            state.dragStart = null;
            if (moved) pushHistory();
            render();
            return;
        }
        const op = state.currentOp;
        state.currentOp = null;
        if (!op) return;
        if (op.type === 'frame' || op.type === 'rect' || op.type === 'arrow') {
            const w = Math.abs((op.x2 ?? op.x) - op.x);
            const h = Math.abs((op.y2 ?? op.y) - op.y);
            if (w < 4 && h < 4) {
                render();
                return;
            }
            const label = op.type === 'frame'
                ? op.label
                : op.type === 'arrow'
                    ? `Arrow ${state.layers.filter((l) => l.kind === 'arrow').length + 1}`
                    : `${op.shape === 'ellipse' ? 'Circle' : 'Shape'} ${state.layers.filter((l) => l.kind === 'shape').length + 1}`;
            const kind = op.type === 'rect' ? 'shape' : op.type;
            const objLayer = createEmptyLayer(label, kind);
            objLayer.items.push(op);
            state.layers.push(objLayer);
            state.activeLayerId = objLayer.id;
            state.selectedItemId = op.id;
            pushHistory();
            renderLayersPanel();
            syncContextualOptions();
            render();
            return;
        }
        const layer = activeLayer();
        if (layer && !layer.locked) {
            layer.items.push(op);
            pushHistory();
            renderLayersPanel();
        }
        render();
    };
    canvas.addEventListener('pointerup', finishPointer);
    canvas.addEventListener('pointercancel', finishPointer);
    canvas.addEventListener('dblclick', (event) => {
        const [x, y] = canvasPoint(event);
        const hit = hitTestItem(x, y);
        if (hit && hit.item.type === 'text' && !hit.layer.locked) {
            state.activeLayerId = hit.layer.id;
            state.selectedItemId = hit.item.id;
            openInlineText(hit.item.x, hit.item.y, event.clientX, event.clientY, hit.item);
        }
    });

    // Keyboard shortcuts while dialog is open (Photoshop-style)
    dialog.addEventListener('keydown', (event) => {
        if (event.target && /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName)) return;
        const key = event.key.toLowerCase();
        const mod = event.metaKey || event.ctrlKey;

        if (mod && key === 'z') {
            event.preventDefault();
            if (event.shiftKey) redo();
            else undo();
            return;
        }
        if (mod && key === 'y') {
            event.preventDefault();
            redo();
            return;
        }
        if (mod && key === 'j') {
            event.preventDefault();
            dialog.querySelector('#vp-layer-dup')?.click();
            return;
        }
        if (mod && event.shiftKey && key === 'n') {
            event.preventDefault();
            dialog.querySelector('#vp-layer-add')?.click();
            return;
        }
        if (mod && key === 'd') {
            event.preventDefault();
            state.marquee = null;
            state.selectedItemId = null;
            render();
            return;
        }
        if (mod && key === 's') {
            event.preventDefault();
            dialog.querySelector('#vp-export-png')?.click();
            return;
        }
        if (mod && (key === '=' || key === '+')) {
            event.preventDefault();
            dialog.querySelector('#vp-zoom-in')?.click();
            return;
        }
        if (mod && (key === '-' || key === '_')) {
            event.preventDefault();
            dialog.querySelector('#vp-zoom-out')?.click();
            return;
        }
        if (mod && key === '0') {
            event.preventDefault();
            state.zoom = 1;
            if (typeof applyZoom === 'function') applyZoom();
            syncBrushCursor();
            return;
        }
        if (event.key === 'Delete' || event.key === 'Backspace') {
            event.preventDefault();
            if (deleteSelection()) return;
            const active = getActiveLayer();
            if (active && !active.locked) {
                if (active.items.length > 0) {
                    pushHistory();
                    active.items = [];
                    state.selectedItemId = null;
                    renderLayersPanel();
                    render();
                } else if (state.layers.length > 1) {
                    dialog.querySelector('#vp-layer-delete')?.click();
                }
            }
            return;
        }
        if (event.key === 'Escape' && (state.marquee || state.selectedItemId)) {
            event.preventDefault();
            state.marquee = null;
            state.selectedItemId = null;
            render();
            return;
        }
        if (!mod && !event.altKey) {
            // Brush / eraser size: + / = / ] to grow, - / _ / [ to shrink
            if (key === '+' || key === '=' || key === ']') {
                event.preventDefault();
                const step = state.size >= 20 ? 4 : state.size >= 8 ? 2 : 1;
                const maxSize = Number(sizeInput?.max) || 80;
                state.size = clamp((state.size || 3) + step, 1, maxSize);
                if (sizeInput) sizeInput.value = String(state.size);
                if (sizeValue) sizeValue.textContent = state.size + 'px';
                syncBrushCursor();
                return;
            }
            if (key === '-' || key === '_' || key === '[') {
                event.preventDefault();
                const step = state.size > 20 ? 4 : state.size > 8 ? 2 : 1;
                state.size = clamp((state.size || 3) - step, 1, Number(sizeInput?.max) || 80);
                if (sizeInput) sizeInput.value = String(state.size);
                if (sizeValue) sizeValue.textContent = state.size + 'px';
                syncBrushCursor();
                return;
            }
            // Opacity quick-set (1-9 = 10%-90%, 0 = 100%)
            if (/^[0-9]$/.test(key)) {
                event.preventDefault();
                const pct = key === '0' ? 100 : Number(key) * 10;
                state.opacity = pct / 100;
                if (opacityInput) opacityInput.value = String(pct);
                if (opacityValue) opacityValue.textContent = pct + '%';
                return;
            }
            const shortcuts = { v: 'move', m: 'marquee', b: 'pen', e: 'eraser', l: 'arrow', u: 'rect', f: 'frame', t: 'text', g: 'fill', i: 'eyedropper' };
            if (shortcuts[key]) {
                if (key === 'f' && !dialog.querySelector('[data-vp-tool="frame"]')) return;
                event.preventDefault();
                setTool(shortcuts[key]);
            } else if (key === 'p') {
                event.preventDefault();
                fileInput?.click();
            } else if (key === 'x') {
                event.preventDefault();
                dialog.querySelector('#vp-swap-colors')?.click();
            } else if (key === 'd') {
                event.preventDefault();
                dialog.querySelector('#vp-reset-colors')?.click();
            }
        }
    });

    // Clipboard screenshot paste directly onto a new layer
    dialog.addEventListener('paste', (event) => {
        const items = event.clipboardData?.items;
        if (!items) return;
        for (const item of items) {
            if (item.type.startsWith('image/')) {
                const file = item.getAsFile();
                if (file) {
                    event.preventDefault();
                    addImageFromFile(file);
                    return;
                }
            }
        }
    });

    // Expand / restore full-viewport toggle
    const expandBtn = dialog.querySelector('#vp-expand-toggle');
    expandBtn?.addEventListener('click', () => {
        const expanded = dialog.classList.toggle('is-expanded');
        expandBtn.setAttribute('aria-pressed', String(expanded));
        expandBtn.title = expanded ? 'Restore size' : 'Expand visual plan';
        expandBtn.setAttribute('aria-label', expanded ? 'Restore size' : 'Expand visual plan');
        expandBtn.innerHTML = expanded
            ? '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6 2.5V6H2.5M10 6V2.5h3.5M13.5 10H10v3.5M2.5 10H6v3.5"/></svg>'
            : '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2.5 6V2.5H6M10 2.5h3.5V6M13.5 10v3.5H10M6 13.5H2.5V10"/></svg>';
    });

    // Dialog close (explicit Cancel / X only; clicking backdrop overlay must not close), PNG, PSD, Done attach
    dialog.addEventListener('click', (event) => {
        if (event.target.closest('[data-visual-plan-close]')) {
            commitInlineText();
            dialog.close();
        }
    });

    dialog.querySelector('#vp-export-png')?.addEventListener('click', () => {
        commitInlineText();
        exportPngDownload();
    });
    dialog.querySelector('#vp-export-psd')?.addEventListener('click', () => {
        commitInlineText();
        exportPsdDownload();
    });

    dialog.querySelector('#visual-plan-done')?.addEventListener('click', () => {
        commitInlineText();
        const clean = buildCleanCanvas();
        clean.toBlob(async (blob) => {
            if (!blob) return toast?.('Could not export the sketch.', 'error');
            const file = new File([blob], `visual-plan-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-')}.png`, { type: 'image/png' });
            dialog.close();
            try {
                await activeOnAttach?.(file);
                resetDocument();
            } catch (error) {
                toast?.(error?.message || 'Could not attach the sketch.', 'error');
            }
        }, 'image/png');
    });

    // Initialize clean document on first creation
    resetDocument();
    syncContextualOptions();

    return {
        open(opts = {}) {
            activeOnAttach = opts?.onAttach || onAttach;
            if (dialog.parentElement !== document.body) document.body.append(dialog);
            syncContextualOptions();
            renderLayersPanel();
            render();
            dialog.showModal();
        },
        reset: resetDocument,
        exportPsdBlob() {
            const clean = buildCleanCanvas();
            const compRgba = clean.getContext('2d').getImageData(0, 0, state.width, state.height).data;
            const psdLayers = state.layers.map((layer) => ({
                name: layer.name,
                visible: layer.visible,
                opacity: layer.opacity,
                rgba: renderLayerToOffscreen(layer, false).getContext('2d').getImageData(0, 0, state.width, state.height).data,
            }));
            return encodePsdBlob(state.width, state.height, psdLayers, compRgba);
        },
        getState: () => state,
    };
}
