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
        const longest = Math.max(...lines.map((l) => l.length), 1);
        const estW = Math.max(40, longest * size * 0.58);
        const estH = Math.max(size * 1.25, lines.length * size * 1.3);
        return { x: item.x, y: item.y - size * 0.9, w: estW, h: estH };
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

    const state = {
        width: 1200,
        height: 720,
        bgColor: '#ffffff',
        bgTransparent: false,
        fgColor: '#1b2140',
        tool: 'pen',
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

    function createEmptyLayer(name) {
        return {
            id: uid('layer'),
            name,
            visible: true,
            locked: false,
            opacity: 1,
            items: [],
        };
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
        const t = state.tool;
        dialog.querySelectorAll('[data-vp-opt]').forEach((node) => {
            const modes = (node.dataset.vpOpt || '').split(',');
            node.classList.toggle('hidden', !modes.includes(t) && !modes.includes('all'));
        });
        canvas.style.cursor = TOOL_CURSORS[t] || 'crosshair';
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

        for (const layer of state.layers) {
            if (!layer.visible) continue;
            const layerBuf = renderLayerToOffscreen(layer, true);
            ctx.save();
            ctx.globalAlpha = clamp(layer.opacity ?? 1, 0, 1);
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
    let inlineTextOpenedAt = 0;

    function openInlineText(cx, cy, clientX, clientY) {
        if (!textOverlay || !stage) return;
        pendingTextPos = { x: cx, y: cy };
        inlineTextOpenedAt = performance.now();
        const sRect = stage.getBoundingClientRect();
        const left = clamp(clientX - sRect.left, 12, Math.max(12, sRect.width - 210));
        const top = clamp(clientY - sRect.top - 14, 12, Math.max(12, sRect.height - 64));
        textOverlay.style.left = `${left}px`;
        textOverlay.style.top = `${top}px`;
        textOverlay.style.fontFamily = FONT_FAMILIES[state.fontKey] || FONT_FAMILIES.sans;
        textOverlay.style.fontSize = `${clamp(Math.round(state.fontSize * 0.78), 13, 28)}px`;
        textOverlay.style.fontWeight = state.fontBold ? '700' : '500';
        textOverlay.style.color = state.fgColor;
        textOverlay.value = '';
        textOverlay.classList.remove('hidden');
        requestAnimationFrame(() => textOverlay.focus());
    }

    function commitInlineText() {
        if (!textOverlay || textOverlay.classList.contains('hidden')) return;
        const val = textOverlay.value.trim();
        const pos = pendingTextPos;
        pendingTextPos = null;
        textOverlay.classList.add('hidden');
        textOverlay.value = '';
        if (!val || !pos) return;
        const layer = activeLayer();
        if (!layer || layer.locked) return;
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
        layer.items.push(item);
        state.selectedItemId = item.id;
        pushHistory();
        renderLayersPanel();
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
                const imgLayer = createEmptyLayer(file.name ? file.name.replace(/\.[^.]+$/, '').slice(0, 22) : `Image ${state.layers.length + 1}`);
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
            if (layerOpacityVal) layerOpacityVal.textContent = `${layerOpacityInput.value}%`;
        }

        const rows = [];
        // Top-most layer displayed first (Photoshop convention)
        for (let i = state.layers.length - 1; i >= 0; i--) {
            const layer = state.layers[i];
            const isActive = layer.id === state.activeLayerId;
            const badge = `${layer.items.length}`;
            rows.push(
                `<div class="vp-layer-row${isActive ? ' active' : ''}${layer.visible ? '' : ' is-hidden'}" data-vp-layer-id="${layer.id}">` +
                    `<button type="button" class="vp-layer-eye" data-vp-layer-vis="${layer.id}" title="${layer.visible ? 'Hide layer' : 'Show layer'}" aria-label="${layer.visible ? 'Hide layer' : 'Show layer'}">` +
                        (layer.visible
                            ? '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M1.5 8s2.5-4.5 6.5-4.5S14.5 8 14.5 8s-2.5 4.5-6.5 4.5S1.5 8 1.5 8z"/><circle cx="8" cy="8" r="2"/></svg>'
                            : '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 2l12 12M6.5 3.7A6.7 6.7 0 0 1 8 3.5c4 0 6.5 4.5 6.5 4.5a11 11 0 0 1-2.1 2.5M4.1 5.6A11 11 0 0 0 1.5 8s2.5 4.5 6.5 4.5c1.1 0 2.1-.3 3-.8"/></svg>') +
                    '</button>' +
                    `<span class="vp-layer-name" data-vp-layer-rename="${layer.id}" title="Double-click to rename">${escapeHtml(layer.name)}</span>` +
                    `<span class="vp-layer-count">${badge}</span>` +
                    `<button type="button" class="vp-layer-lock${layer.locked ? ' locked' : ''}" data-vp-layer-lock="${layer.id}" title="${layer.locked ? 'Unlock layer' : 'Lock layer'}" aria-label="${layer.locked ? 'Unlock layer' : 'Lock layer'}">` +
                        '<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="3.5" y="7" width="9" height="6.5" rx="1.5"/><path d="M5.5 7V5a2.5 2.5 0 0 1 5 0v2"/></svg>' +
                    '</button>' +
                '</div>'
            );
        }

        // Background row pinned at bottom
        rows.push(
            `<div class="vp-layer-row vp-layer-bg${state.bgTransparent ? ' is-hidden' : ''}">` +
                `<button type="button" class="vp-layer-eye" data-vp-bg-toggle title="${state.bgTransparent ? 'Show solid background' : 'Make background transparent'}" aria-label="Toggle background transparency">` +
                    (state.bgTransparent
                        ? '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 2l12 12M6.5 3.7A6.7 6.7 0 0 1 8 3.5c4 0 6.5 4.5 6.5 4.5"/></svg>'
                        : '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M1.5 8s2.5-4.5 6.5-4.5S14.5 8 14.5 8s-2.5 4.5-6.5 4.5S1.5 8 1.5 8z"/><circle cx="8" cy="8" r="2"/></svg>') +
                '</button>' +
                `<span class="vp-bg-chip" style="background:${state.bgTransparent ? 'transparent' : state.bgColor}"></span>` +
                '<span class="vp-layer-name">Background</span>' +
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
    sizeInput?.addEventListener('input', () => {
        state.brushSize = Number(sizeInput.value) || 3;
        if (sizeValue) sizeValue.textContent = `${state.brushSize}px`;
    });
    opacityInput?.addEventListener('input', () => {
        state.brushOpacity = clamp((Number(opacityInput.value) || 100) / 100, 0.1, 1);
        if (opacityValue) opacityValue.textContent = `${Math.round(state.brushOpacity * 100)}%`;
    });
    fillCheck?.addEventListener('change', () => {
        state.shapeFill = Boolean(fillCheck.checked);
    });
    shapeSelect?.addEventListener('change', () => {
        state.shapeVariant = shapeSelect.value || 'rect';
    });
    fontSelect?.addEventListener('change', () => {
        state.fontKey = fontSelect.value || 'sans';
    });
    fontSizeInput?.addEventListener('input', () => {
        state.fontSize = clamp(Number(fontSizeInput.value) || 22, 10, 96);
    });
    fontBoldBtn?.addEventListener('click', () => {
        state.fontBold = !state.fontBold;
        fontBoldBtn.setAttribute('aria-pressed', String(state.fontBold));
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
        layer.opacity = clamp((Number(layerOpacityInput.value) || 100) / 100, 0, 1);
        if (layerOpacityVal) layerOpacityVal.textContent = `${Math.round(layer.opacity * 100)}%`;
        render();
    });
    layerOpacityInput?.addEventListener('change', () => pushHistory());

    layersList?.addEventListener('click', (event) => {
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
                renderLayersPanel();
            }
            return;
        }
        const row = event.target.closest('[data-vp-layer-id]');
        if (row) {
            state.activeLayerId = row.dataset.vpLayerId;
            renderLayersPanel();
        }
    });

    layersList?.addEventListener('dblclick', (event) => {
        const nameEl = event.target.closest('[data-vp-layer-rename]');
        if (!nameEl) return;
        const l = state.layers.find((x) => x.id === nameEl.dataset.vpLayerRename);
        if (!l) return;
        const input = document.createElement('input');
        input.type = 'text';
        input.className = 'vp-layer-rename-input';
        input.value = l.name;
        nameEl.replaceWith(input);
        input.focus();
        input.select();
        const done = () => {
            const next = input.value.trim();
            if (next) l.name = next.slice(0, 28);
            renderLayersPanel();
        };
        input.addEventListener('blur', done);
        input.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') input.blur();
            if (e.key === 'Escape') renderLayersPanel();
        });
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
            openInlineText(x, y, event.clientX, event.clientY);
            return;
        }

        if (tool === 'move') {
            if (hitResizeHandle(x, y)) {
                const found = findItemById(state.selectedItemId);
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
                render();
            } else {
                state.selectedItemId = null;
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

        // Drawing tools require unlocked active layer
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

    // Keyboard shortcuts while dialog is open
    dialog.addEventListener('keydown', (event) => {
        if (event.target && /^(INPUT|TEXTAREA|SELECT)$/.test(event.target.tagName)) return;
        const key = event.key.toLowerCase();
        if ((event.metaKey || event.ctrlKey) && key === 'z') {
            event.preventDefault();
            if (event.shiftKey) redo();
            else undo();
            return;
        }
        if ((event.metaKey || event.ctrlKey) && key === 'y') {
            event.preventDefault();
            redo();
            return;
        }
        if (event.key === 'Delete' || event.key === 'Backspace') {
            if (deleteSelection()) event.preventDefault();
            return;
        }
        if (event.key === 'Escape' && (state.marquee || state.selectedItemId)) {
            event.preventDefault();
            state.marquee = null;
            state.selectedItemId = null;
            render();
            return;
        }
        const shortcuts = { v: 'move', m: 'marquee', b: 'pen', e: 'eraser', l: 'arrow', u: 'rect', f: 'frame', t: 'text', g: 'fill', i: 'eyedropper' };
        if (!event.metaKey && !event.ctrlKey && !event.altKey) {
            if (shortcuts[key]) {
                event.preventDefault();
                setTool(shortcuts[key]);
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

    // Dialog close, PNG, PSD, Done attach
    dialog.addEventListener('click', (event) => {
        if (event.target === dialog || event.target.closest('[data-visual-plan-close]')) {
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
                await onAttach?.(file);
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
        open() {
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
