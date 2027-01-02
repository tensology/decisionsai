// OpenPencil-level visual page editor over the persisted .pen scene.
// Pure scene operations are exported for unit tests; mountOpenPencilEditor wires
// the layers list, artboards, selection, move/resize/align/snap, inline text,
// theme-bound properties, undo/redo and revision-checked save endpoints.
import { nextSceneLayerId, sceneLayerRows } from './layer-editor.js?v=20270114-openpencil1';
import { safeColour } from './inline-edit/sanitize.js?v=20270114-openpencil1';
import { applySceneText, startSceneTextEdit } from './inline-edit/scene-inline.js?v=20270114-openpencil1';

export const SNAP_GRID = 8;
export const SNAP_THRESHOLD = 6;
export const ALIGN_MODES = ['left', 'centerX', 'right', 'top', 'centerY', 'bottom'];
const TEXT_TYPES = new Set(['TEXT', 'HEADING', 'BUTTON', 'INPUT', 'LINK', 'NOTE']);
const MIN_SIZE = 8;

const clone = (value) => JSON.parse(JSON.stringify(value));
const num = (value, fallback = 0) => {
    const n = Number(value);
    return Number.isFinite(n) ? n : fallback;
};

export function cloneScene(scene) { return clone(scene); }

function framesOf(scene) {
    const pages = scene?.document?.pages;
    if (!Array.isArray(pages) || !pages.length) return [];
    if (!Array.isArray(pages[0].frames)) pages[0].frames = [];
    return pages[0].frames;
}

export function rootFrame(scene) {
    return framesOf(scene)[0] || null;
}

export function artboardFor(scene, device = 'desktop') {
    const frames = framesOf(scene);
    if (!frames.length) return null;
    if (device === 'tablet') {
        return scene.document.pages.find(page => page.viewport === 1024 && page.state === 'populated')?.frames[0] || frames[0];
    }
    if (device === 'phone') {
        const inlinePhone = frames.find(frame => frame.artboard === 'phone');
        if (inlinePhone) return inlinePhone;
        for (const page of scene?.document?.pages || []) {
            if (Number(page?.viewport || 0) > 0 && Number(page.viewport) <= 420 && page.frames?.[0]) {
                return page.frames[0];
            }
        }
        return frames[0];
    }
    return frames.find(frame => frame.artboard !== 'phone') || frames[0];
}

export function ensureArtboard(scene, device) {
    const next = clone(scene);
    if (next.document?.renderer === 'measured-v1') return next;
    const frames = framesOf(next);
    if (!frames.length) return next;
    if (device === 'phone' && !frames.some(frame => frame.artboard === 'phone')) {
        const desktop = frames[0];
        const phone = {
            ...clone(desktop),
            id: `${desktop.id || 'frame'}-phone`,
            name: `${desktop.name || 'Page'} (Phone)`,
            artboard: 'phone',
            x: num(desktop.width, 1440) + 80,
            width: 390,
            height: Math.max(640, Math.round(num(desktop.height, 900) * 1.4)),
        };
        delete phone.children;
        phone.children = (desktop.children || []).map((child, i) => ({ ...clone(child), id: `${child.id || `node-${i}`}-phone` }));
        frames.push(phone);
    }
    return next;
}

export function sceneNodeIndex(frame) {
    const byId = new Map();
    const parentOf = new Map();
    const absOf = new Map();
    const visit = (node, parent, offsetX, offsetY) => {
        if (!node || typeof node !== 'object') return;
        if (!node.id) node.id = `node-${byId.size + 1}`;
        const abs = { x: offsetX + num(node.x), y: offsetY + num(node.y), width: num(node.width), height: num(node.height) };
        byId.set(node.id, node);
        parentOf.set(node.id, parent || null);
        absOf.set(node.id, abs);
        for (const child of Array.isArray(node.children) ? node.children : []) {
            visit(child, node, abs.x, abs.y);
        }
    };
    if (frame) visit(frame, null, 0, 0);
    return { byId, parentOf, absOf, root: frame };
}

function indexFor(scene, device = 'desktop') {
    return sceneNodeIndex(artboardFor(scene, device));
}

export function snapValue(value, { grid = SNAP_GRID, disabled = false } = {}) {
    if (disabled || !grid) return Math.round(value);
    return Math.round(value / grid) * grid;
}

export function snapRectToSiblings(rect, siblings = [], { grid = SNAP_GRID, threshold = SNAP_THRESHOLD, disabled = false } = {}) {
    if (disabled) return { x: Math.round(rect.x), y: Math.round(rect.y), guides: [] };
    let x = snapValue(rect.x, { grid });
    let y = snapValue(rect.y, { grid });
    const guides = [];
    const xEdges = [['x', x], ['right', x + rect.width], ['centerX', x + rect.width / 2]];
    const yEdges = [['y', y], ['bottom', y + rect.height], ['centerY', y + rect.height / 2]];
    for (const sib of siblings) {
        const targetsX = [sib.x, sib.x + sib.width, sib.x + sib.width / 2];
        const targetsY = [sib.y, sib.y + sib.height, sib.y + sib.height / 2];
        for (let i = 0; i < xEdges.length; i += 1) {
            for (const target of targetsX) {
                const delta = target - xEdges[i][1];
                if (Math.abs(delta) <= threshold) { x += delta; if (!guides.includes(`x:${target}`)) guides.push(`x:${target}`); }
            }
        }
        for (let i = 0; i < yEdges.length; i += 1) {
            for (const target of targetsY) {
                const delta = target - yEdges[i][1];
                if (Math.abs(delta) <= threshold) { y += delta; if (!guides.includes(`y:${target}`)) guides.push(`y:${target}`); }
            }
        }
    }
    return { x: Math.round(x), y: Math.round(y), guides };
}

export function selectNode(selection, id, additive = false) {
    const current = new Set(selection || []);
    if (!id) { current.clear(); return []; }
    if (additive) {
        if (current.has(id)) current.delete(id); else current.add(id);
    } else {
        current.clear();
        current.add(id);
    }
    return [...current];
}

export function moveNodes(scene, ids, dx, dy, { device = 'desktop', snap = true, grid = SNAP_GRID, threshold = SNAP_THRESHOLD } = {}) {
    const next = clone(scene);
    const { byId, parentOf, absOf } = indexFor(next, device);
    const selected = (Array.isArray(ids) ? ids : [ids]).map(id => byId.get(id)).filter(Boolean);
    if (!selected.length || !Number.isFinite(dx) || !Number.isFinite(dy)) return next;
    const absRects = selected.map(node => absOf.get(node.id));
    const minX = Math.min(...absRects.map(r => r.x));
    const minY = Math.min(...absRects.map(r => r.y));
    const maxX = Math.max(...absRects.map(r => r.x + r.width));
    const maxY = Math.max(...absRects.map(r => r.y + r.height));
    const bbox = { x: minX + dx, y: minY + dy, width: maxX - minX, height: maxY - minY };
    const selectedIds = new Set(selected.map(node => node.id));
    const siblings = [...byId.values()]
        .filter(node => !selectedIds.has(node.id) && !['FRAME', 'PAGE'].includes(node.type))
        .map(node => absOf.get(node.id))
        .filter(Boolean);
    const snapped = snapRectToSiblings(bbox, siblings, { grid, threshold, disabled: !snap });
    const adjX = snapped.x - bbox.x;
    const adjY = snapped.y - bbox.y;
    for (const node of selected) {
        if (!parentOf.get(node.id)) continue;
        node.x = Math.round((num(node.x) + dx + adjX) * 100) / 100;
        node.y = Math.round((num(node.y) + dy + adjY) * 100) / 100;
    }
    return next;
}

export function resizeNode(scene, id, { x, y, width, height } = {}, { device = 'desktop', snap = true, grid = SNAP_GRID } = {}) {
    const next = clone(scene);
    const { byId, parentOf } = indexFor(next, device);
    const node = byId.get(id);
    if (!node || !parentOf.get(id)) return next;
    if (Number.isFinite(width)) node.width = Math.max(MIN_SIZE, snap ? snapValue(width, { grid, disabled: !snap }) : Math.round(width));
    if (Number.isFinite(height)) node.height = Math.max(MIN_SIZE, snap ? snapValue(height, { grid, disabled: !snap }) : Math.round(height));
    if (Number.isFinite(x)) node.x = Math.round(x);
    if (Number.isFinite(y)) node.y = Math.round(y);
    return next;
}

export function alignNodes(scene, ids, mode, { device = 'desktop' } = {}) {
    const next = clone(scene);
    if (!ALIGN_MODES.includes(mode)) return next;
    const { byId, parentOf, absOf } = indexFor(next, device);
    const selected = (Array.isArray(ids) ? ids : [ids]).map(id => byId.get(id)).filter(node => node && parentOf.get(node.id));
    if (!selected.length) return next;
    let bounds;
    if (selected.length === 1) {
        const parent = parentOf.get(selected[0].id);
        const pAbs = absOf.get(parent.id);
        bounds = { x: pAbs.x, y: pAbs.y, width: num(parent.width, pAbs.width), height: num(parent.height, pAbs.height) };
        if (!bounds.width || !bounds.height) return next;
    } else {
        const rects = selected.map(node => absOf.get(node.id));
        const minX = Math.min(...rects.map(r => r.x));
        const minY = Math.min(...rects.map(r => r.y));
        const maxX = Math.max(...rects.map(r => r.x + r.width));
        const maxY = Math.max(...rects.map(r => r.y + r.height));
        bounds = { x: minX, y: minY, width: maxX - minX, height: maxY - minY };
    }
    for (const node of selected) {
        const abs = absOf.get(node.id);
        if (mode === 'left') node.x = num(node.x) + (bounds.x - abs.x);
        else if (mode === 'centerX') node.x = num(node.x) + (bounds.x + bounds.width / 2 - (abs.x + abs.width / 2));
        else if (mode === 'right') node.x = num(node.x) + (bounds.x + bounds.width - (abs.x + abs.width));
        else if (mode === 'top') node.y = num(node.y) + (bounds.y - abs.y);
        else if (mode === 'centerY') node.y = num(node.y) + (bounds.y + bounds.height / 2 - (abs.y + abs.height / 2));
        else if (mode === 'bottom') node.y = num(node.y) + (bounds.y + bounds.height - (abs.y + abs.height));
        node.x = Math.round(node.x);
        node.y = Math.round(node.y);
    }
    return next;
}

function resolveToken(tokens, ref) {
    if (!ref) return null;
    if (typeof ref === 'object') {
        const group = tokens?.[ref.token];
        if (Array.isArray(group)) return group[num(ref.index)] ?? null;
        return ref.value ?? null;
    }
    const value = String(ref);
    if (!value.startsWith('token:')) return value;
    const [groupName, idx] = value.slice(6).split(/[.:]/);
    const group = tokens?.[groupName];
    return Array.isArray(group) ? group[num(idx)] ?? null : null;
}

function resolveColour(value, tokens) {
    const raw = resolveToken(tokens, value);
    if (raw == null) return '';
    return safeColour(String(raw));
}

function resolveSize(value, tokens) {
    const raw = resolveToken(tokens, value);
    if (raw == null || raw === '') return null;
    const n = parseFloat(String(raw));
    return Number.isFinite(n) ? n : null;
}

function textTargets(scene, node, device) {
    if (scene.document?.renderer !== 'measured-v1' || node?.type !== 'TEXT') return [];
    if (!node.id || node.id.startsWith('layer-')) return [node];
    const current = scene.document.pages.find(page => page.frames.includes(artboardFor(scene, device)));
    if (!current?.role) return [node];
    return scene.document.pages.filter(page => page.role === current.role)
        .flatMap(page => page.frames[0]?.children || [])
        .filter(other => other.id === node.id && other.type === node.type && other.characters === node.characters);
}

function inspectorColour(node) {
    const value = safeColour(String(node?.color || node?.fills?.[0]?.color || ''));
    const rgb = value?.match(/^rgb\((\d+), *(\d+), *(\d+)\)$/);
    return rgb ? '#' + rgb.slice(1).map(n => Number(n).toString(16).padStart(2, '0')).join('') : value || '#ffffff';
}

export function applyNodeProps(scene, ids, props = {}, { device = 'desktop', tokens = {} } = {}) {
    const next = clone(scene);
    const { byId, parentOf } = indexFor(next, device);
    const selected = (Array.isArray(ids) ? ids : [ids]).map(id => byId.get(id)).filter(node => node && parentOf.get(node.id));
    for (const node of selected) {
        if (props.text !== undefined || props.characters !== undefined) {
            const patch = applySceneText(node, props.text ?? props.characters);
            if (patch) node.characters = patch.characters;
        }
        if (props.placeholder !== undefined) {
            node.placeholder = String(props.placeholder ?? '').trim();
            if (node.binding === 'orders.search_query') {
                for (const page of next.document.pages) {
                    for (const sibling of page.frames[0].children) {
                        if (sibling.binding === node.binding) sibling.placeholder = node.placeholder;
                    }
                }
            }
        }
        if (props.fill !== undefined) {
            const color = resolveColour(props.fill, tokens);
            if (color) {
                const targets = textTargets(next, node, device);
                if (targets.length) targets.forEach(target => { target.color = color; });
                else node.fills = [{ type: 'SOLID', color }];
                if (typeof props.fill === 'object' || String(props.fill).startsWith('token:')) {
                    node.themeBindings = { ...(node.themeBindings || {}), fill: props.fill };
                }
            }
        }
        if (props.border !== undefined || props.borderColor !== undefined) {
            const color = resolveColour(props.border ?? props.borderColor, tokens);
            if (color) node.strokes = [{ type: 'SOLID', color }];
        }
        if (props.borderWidth !== undefined) node.borderWidth = Math.max(0, num(props.borderWidth));
        if (props.radius !== undefined || props.cornerRadius !== undefined) {
            const radius = resolveSize(props.radius ?? props.cornerRadius, tokens);
            if (radius !== null) node.cornerRadius = Math.max(0, radius);
        }
        if (props.padding !== undefined) {
            const padding = resolveSize(props.padding, tokens);
            if (padding !== null) node.padding = Math.max(0, padding);
        }
        if (props.gap !== undefined) {
            const gap = resolveSize(props.gap, tokens);
            if (gap !== null) node.gap = Math.max(0, gap);
        }
        if (props.fontSize !== undefined) {
            const size = resolveSize(props.fontSize, tokens);
            if (size !== null) node.fontSize = Math.max(6, size);
        }
        if (props.fontWeight !== undefined) node.fontWeight = String(props.fontWeight);
        if (props.fontFamily !== undefined) node.fontFamily = String(props.fontFamily);
        if (props.lineHeight !== undefined) node.lineHeight = num(props.lineHeight, node.lineHeight);
        if (props.opacity !== undefined) node.opacity = Math.max(0, Math.min(1, num(props.opacity, 1)));
        if (props.theme && typeof props.theme === 'object') {
            for (const [key, ref] of Object.entries(props.theme)) {
                const value = resolveToken(tokens, ref);
                if (value == null) continue;
                if (key === 'fill') {
                    const color = safeColour(String(value));
                    if (color) node.fills = [{ type: 'SOLID', color }];
                } else if (key === 'fontSize') node.fontSize = parseFloat(String(value)) || node.fontSize;
                else if (key === 'radius') node.cornerRadius = parseFloat(String(value)) || node.cornerRadius;
                else if (key === 'padding') node.padding = parseFloat(String(value)) || 0;
                node.themeBindings = { ...(node.themeBindings || {}), [key]: ref };
            }
        }
        if (props.layoutMode && ['NONE', 'HORIZONTAL', 'VERTICAL', 'GRID'].includes(props.layoutMode)) node.layoutMode = props.layoutMode;
        if (props.gridColumns !== undefined) node.gridColumns = Math.max(1, Math.round(num(props.gridColumns, 1)));
        if (props.componentId !== undefined) node.componentId = String(props.componentId);
    }
    return next;
}

export function sharedEditImpact(scene, ids, { device = 'desktop' } = {}) {
    const { byId, parentOf } = indexFor(scene, device);
    const idList = (Array.isArray(ids) ? ids : [ids]).filter(Boolean);
    const components = new Set();
    for (const id of idList) {
        let cur = byId.get(id);
        while (cur) {
            const comp = String(cur.sharedComponent || cur.componentId || '').trim();
            if (comp) components.add(comp);
            const parent = parentOf.get(cur.id);
            cur = typeof parent === 'string' ? byId.get(parent) : (parent || null);
        }
    }
    if (!components.size) {
        return { shared: false, components: [], affectedIds: [], message: '' };
    }
    const affectedIds = [];
    const visit = (node) => {
        if (!node || typeof node !== 'object') return;
        const comp = String(node.sharedComponent || node.componentId || '').trim();
        if (comp && components.has(comp) && node.id) affectedIds.push(node.id);
        for (const child of node.children || []) visit(child);
    };
    for (const page of scene?.document?.pages || []) {
        for (const frame of page?.frames || []) visit(frame);
    }
    const list = [...components];
    return {
        shared: true,
        components: list,
        affectedIds,
        message: `Shared component (${list.join(', ')}) · affects ${affectedIds.length} instance${affectedIds.length === 1 ? '' : 's'} across artboards and pages sharing it.`,
    };
}

export function addNodeToFrame(scene, parentId, node, { device = 'desktop', index } = {}) {
    const next = clone(scene);
    const frame = artboardFor(next, device);
    if (!frame || !node || typeof node !== 'object') return next;
    const { byId } = indexFor(next, device);
    const parent = parentId ? byId.get(parentId) : frame;
    if (!parent) return next;
    const id = node.id || `node-${Date.now().toString(36)}-${byId.size}`;
    if (byId.has(id)) return next;
    const built = {
        id,
        type: node.type || 'FRAME',
        name: node.name || node.characters || node.type || 'Layer',
        x: Math.round(num(node.x, 0)),
        y: Math.round(num(node.y, 0)),
        width: Math.max(MIN_SIZE, Math.round(num(node.width, 240))),
        height: Math.max(MIN_SIZE, Math.round(num(node.height, 120))),
        children: Array.isArray(node.children) ? clone(node.children) : [],
        ...node,
        id,
    };
    if (!Array.isArray(parent.children)) parent.children = [];
    const at = Number.isInteger(index) ? Math.max(0, Math.min(parent.children.length, index)) : parent.children.length;
    parent.children.splice(at, 0, built);
    return next;
}

export function deleteNodes(scene, ids, { device = 'desktop' } = {}) {
    const next = clone(scene);
    const { byId, parentOf } = indexFor(next, device);
    const remove = new Set((Array.isArray(ids) ? ids : [ids]).filter(id => byId.has(id) && parentOf.get(id)));
    if (!remove.size) return next;
    const prune = (node) => {
        if (!Array.isArray(node.children)) return;
        node.children = node.children.filter(child => !remove.has(child.id));
        node.children.forEach(prune);
    };
    prune(artboardFor(next, device));
    return next;
}

export function groupNodes(scene, ids, { device = 'desktop' } = {}) {
    const next = clone(scene);
    const { byId, parentOf, absOf } = indexFor(next, device);
    const nodes = (Array.isArray(ids) ? ids : [ids]).map(id => byId.get(id)).filter(node => node && parentOf.get(node.id));
    if (nodes.length < 2) return next;
    const parent = parentOf.get(nodes[0].id);
    if (!nodes.every(node => parentOf.get(node.id) === parent)) return next;
    const rects = nodes.map(node => absOf.get(node.id));
    const parentAbs = absOf.get(parent.id) || { x: 0, y: 0 };
    const minX = Math.min(...rects.map(r => r.x));
    const minY = Math.min(...rects.map(r => r.y));
    const maxX = Math.max(...rects.map(r => r.x + r.width));
    const maxY = Math.max(...rects.map(r => r.y + r.height));
    const groupX = Math.round(minX - parentAbs.x);
    const groupY = Math.round(minY - parentAbs.y);
    const group = {
        id: `group-${Date.now().toString(36)}`,
        type: 'FRAME',
        name: 'Frame',
        x: groupX,
        y: groupY,
        width: Math.max(MIN_SIZE, Math.round(maxX - minX)),
        height: Math.max(MIN_SIZE, Math.round(maxY - minY)),
        fills: [],
        layoutMode: 'NONE',
        children: nodes.map(node => ({
            ...node,
            x: Math.round(num(node.x) - groupX),
            y: Math.round(num(node.y) - groupY),
        })),
    };
    const removeIds = new Set(nodes.map(node => node.id));
    const firstIndex = parent.children.findIndex(child => removeIds.has(child.id));
    parent.children = parent.children.filter(child => !removeIds.has(child.id));
    parent.children.splice(Math.max(0, firstIndex), 0, group);
    return next;
}

export function createSceneHistory(initialScene) {
    let present = clone(initialScene);
    const undoStack = [];
    const redoStack = [];
    const limit = 100;
    return {
        get scene() { return clone(present); },
        get canUndo() { return undoStack.length > 0; },
        get canRedo() { return redoStack.length > 0; },
        commit(nextScene) {
            if (!nextScene || JSON.stringify(nextScene) === JSON.stringify(present)) return false;
            undoStack.push(clone(present));
            if (undoStack.length > limit) undoStack.shift();
            present = clone(nextScene);
            redoStack.length = 0;
            return true;
        },
        undo() {
            if (!undoStack.length) return null;
            redoStack.push(clone(present));
            present = undoStack.pop();
            return clone(present);
        },
        redo() {
            if (!redoStack.length) return null;
            undoStack.push(clone(present));
            present = redoStack.pop();
            return clone(present);
        },
        replacePresent(nextScene) {
            present = clone(nextScene);
        },
        reset(nextScene) {
            present = clone(nextScene);
            undoStack.length = 0;
            redoStack.length = 0;
        },
    };
}

export function createSceneEditorApi({ baseUrl = '/api', workspaceId, screenId, fetchImpl = globalThis.fetch } = {}) {
    const root = `${String(baseUrl).replace(/\/$/, '')}/workflows/studio/plan-workspaces/${encodeURIComponent(workspaceId)}/interface-shots/${encodeURIComponent(screenId)}`;
    const request = async (path, { method = 'GET', body } = {}) => {
        if (typeof fetchImpl !== 'function') throw new Error('Fetch is unavailable.');
        const response = await fetchImpl(`${root}${path}`, {
            method,
            cache: 'no-store',
            headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
            body: body === undefined ? undefined : JSON.stringify(body),
        });
        let data = {};
        try { data = await response.json(); } catch { data = {}; }
        if (!response.ok) {
            const error = new Error(data.detail || `Scene request failed (${response.status}).`);
            error.status = response.status;
            error.current_revision = data.current_revision;
            if (response.status === 409) error.code = 'scene-revision-conflict';
            throw error;
        }
        return data;
    };
    return {
        base: root,
        async loadScene() {
            try {
                const res = await request('/scene-document');
                return { revision: Number(res.revision || 1), digest: res.digest || '', scene: res.scene, scene_path: res.scene_path || '' };
            } catch (error) {
                if (error.status !== 404) throw error;
                const res = await request('/export-scene', { method: 'POST', body: {} });
                return { revision: Number(res.revision || 1), digest: res.digest || '', scene: res.scene, scene_path: res.scene_path || '' };
            }
        },
        saveScene(scene, expectedRevision) {
            return request('/scene-save', { method: 'POST', body: { scene, expected_revision: expectedRevision } });
        },
        undo() { return request('/scene-undo', { method: 'POST', body: {} }); },
        redo() { return request('/scene-redo', { method: 'POST', body: {} }); },
        renderedHtml() { return request('/scene-html'); },
    };
}

const esc = (value) => String(value ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const nodeName = node => node.name || node.characters || node.type || node.id;
const fillOf = node => {
    const fill = Array.isArray(node.fills) ? node.fills.find(entry => entry?.color)?.color : '';
    return safeColour(String(fill || '')) || 'transparent';
};

export function mountOpenPencilEditor(surface, { scene, revision = 1, tokens = {}, api, onClose = () => {}, onChange = () => {}, onSaved = () => {} }) {
    if (!surface) return null;
    let history = createSceneHistory(scene);
    let currentRevision = Number(revision || 1);
    let actualSize = false;
    let selected = new Set();
    let activeId = null;
    let device = surface.clientWidth < 540 && scene.document?.renderer === 'measured-v1' ? 'phone' : 'desktop';
    let status = '';
    let busy = false;

    surface.innerHTML = `<section class="ope-editor" aria-label="Page editor">
        <style>
            .ope-editor{display:flex;flex-direction:column;height:100%;min-height:0;background:#0f1220;color:#e8ebf5;font:13px/1.4 Inter,system-ui,sans-serif}
            .ope-topbar{display:flex;align-items:center;gap:10px;padding:8px 12px;border-bottom:1px solid rgba(255,255,255,.12);background:#171b2e}
            .ope-topbar strong{font-size:13px;letter-spacing:.01em}.ope-spacer{flex:1}
            .ope-topbar button,.ope-inspector button,.ope-layers button{appearance:none;border:1px solid rgba(255,255,255,.16);background:rgba(255,255,255,.06);color:#e8ebf5;border-radius:6px;padding:5px 9px;font:600 12px/1.2 inherit;cursor:pointer}
            .ope-topbar button:hover,.ope-inspector button:hover{background:rgba(255,255,255,.12)}
            .ope-topbar button[aria-pressed="true"]{background:#2f6fed;border-color:#2f6fed;color:#fff}
            .ope-topbar button.primary{background:#f97316;border-color:#f97316;color:#fff}
            .ope-topbar button:disabled{opacity:.4;cursor:default}
            .ope-status{font-size:12px;color:#aeb6cf;white-space:nowrap;max-width:320px;overflow:hidden;text-overflow:ellipsis}
            .ope-body{display:grid;grid-template-columns:220px minmax(0,1fr) 268px;min-height:0;flex:1}
            .ope-layers,.ope-inspector{overflow:auto;padding:10px;background:#131728;border-right:1px solid rgba(255,255,255,.1)}
            .ope-inspector{border-right:0;border-left:1px solid rgba(255,255,255,.1)}
            .ope-layers h4,.ope-inspector h4{margin:0 0 8px;font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:#98a2c0}
            .ope-tree-row{display:flex;align-items:center;gap:6px;width:100%;text-align:left;margin:1px 0;padding:4px 6px;border:1px solid transparent;background:transparent;border-radius:5px;color:#dce2f4}
            .ope-tree-row[aria-selected="true"]{background:rgba(47,111,237,.25);border-color:#2f6fed}
            .ope-tree-row em{font-size:9px;color:#8f9ab8;font-style:normal;text-transform:uppercase}
            .ope-stage{position:relative;overflow:auto;padding:24px;background:#0b0e19;background-image:radial-gradient(rgba(255,255,255,.07) 1px,transparent 1px);background-size:16px 16px}
            .ope-canvas{position:relative;margin:0 auto;background:#fff;box-shadow:0 12px 40px rgba(0,0,0,.45);transform-origin:top left}
            .ope-node{position:absolute;box-sizing:border-box;overflow:hidden;cursor:move;outline:1px solid transparent}
            .ope-node.is-selected{outline:2px solid #2f6fed;outline-offset:1px}
            .ope-node.is-hover{outline:1px dashed #5b8ff9}
            .ope-node-text{display:flex;align-items:center;width:100%;height:100%;white-space:pre-wrap;overflow:hidden}
            .ope-handle{position:absolute;right:-5px;bottom:-5px;width:10px;height:10px;border:1px solid #2f6fed;background:#fff;cursor:nwse-resize;z-index:5}
            .ope-inline-text{position:fixed;z-index:99999;border:2px solid #2f6fed;border-radius:6px;padding:4px 6px;background:#fff;color:#0f172a;font:600 13px/1.3 Inter,system-ui,sans-serif;box-shadow:0 8px 24px rgba(0,0,0,.3)}
            .ope-field[hidden]{display:none}.ope-field{display:grid;gap:4px;margin-bottom:8px}.ope-field span{font-size:11px;color:#aeb6cf}
            .ope-field input,.ope-field select{width:100%;box-sizing:border-box;border:1px solid rgba(255,255,255,.16);border-radius:6px;background:#0d1120;color:#e8ebf5;padding:5px 7px;font:12px inherit}
            .ope-row{display:grid;grid-template-columns:1fr 1fr;gap:6px}.ope-buttons{display:flex;flex-wrap:wrap;gap:4px;margin-bottom:10px}
            .ope-hint{font-size:11px;color:#98a2c0;margin:0 0 10px}
            .ope-topbar{flex-wrap:wrap}.ope-topbar .ope-buttons{margin:0}
            @container (max-width:820px){
                .ope-body{grid-template-columns:minmax(0,1fr);grid-template-rows:minmax(260px,1fr) 190px}
                .ope-layers{display:none}.ope-inspector{grid-row:2}.ope-stage{grid-row:1}
                .ope-topbar strong{display:none}.ope-topbar{gap:5px}.ope-status{max-width:180px}
            }
            .ope-editor{container-type:inline-size}
            .ope-tree-row span{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
            @container (max-width:540px){
                .ope-stage{padding:12px}.ope-topbar .ope-buttons{gap:3px}
                .ope-body{grid-template-rows:minmax(270px,1fr) 218px}
                .ope-topbar button{padding:6px}
            }
        </style>
        <header class="ope-topbar">
            <strong>Page editor</strong>
            <div class="ope-buttons" role="group" aria-label="Artboard">
                <button type="button" data-ope-artboard="desktop" aria-pressed="true">Desktop</button>
                ${scene.document.pages.some(page => page.viewport === 1024 && page.state === 'populated') ? '<button type="button" data-ope-artboard="tablet">Tablet</button>' : ''}
                <button type="button" data-ope-artboard="phone" aria-pressed="false">Phone</button>
            </div>
            <div class="ope-buttons" role="group" aria-label="History">
                <button type="button" data-ope-undo disabled>Undo</button>
                <button type="button" data-ope-redo disabled>Redo</button>
            </div>
            <button type="button" data-ope-scale>Actual size</button>
            <span class="ope-spacer"></span>
            <span class="ope-status" role="status" data-ope-status></span>
            <button type="button" class="primary" data-ope-save>Save</button>
            <button type="button" data-ope-close>Close</button>
        </header>
        <div class="ope-body">
            <aside class="ope-layers" aria-label="Layers"><h4>Layers</h4><div class="ope-tree" role="tree" data-ope-tree></div></aside>
            <div class="ope-stage"><div class="ope-canvas" data-ope-canvas tabindex="0"></div></div>
            <aside class="ope-inspector" aria-label="Properties">
                <h4>Properties</h4>
                <p class="ope-hint" data-ope-selection>Select a layer</p>
                <p class="ope-hint" data-ope-shared-impact role="status" hidden></p>
                <div class="ope-buttons" role="group" aria-label="Align">
                    ${ALIGN_MODES.map(mode => `<button type="button" data-ope-align="${mode}" title="${mode}">${mode}</button>`).join('')}
                </div>
                <label class="ope-field"><span>Text</span><input data-ope-prop="text" maxlength="500" autocomplete="off"></label>
                <label class="ope-field"><span>Placeholder</span><input data-ope-prop="placeholder" maxlength="200" autocomplete="off"></label>
                <div class="ope-row">
                    <label class="ope-field"><span>Fill</span><input data-ope-prop="fill" type="color" value="#ffffff"></label>
                    <label class="ope-field"><span>Border</span><input data-ope-prop="border" type="color" value="#cbd5e1"></label>
                </div>
                <div class="ope-row">
                    <label class="ope-field"><span>Border width</span><input data-ope-prop="borderWidth" type="number" min="0" max="40"></label>
                    <label class="ope-field"><span>Radius</span><input data-ope-prop="radius" type="number" min="0" max="400"></label>
                </div>
                <div class="ope-row">
                    <label class="ope-field"><span>Padding</span><input data-ope-prop="padding" type="number" min="0" max="200"></label>
                    <label class="ope-field"><span>Gap</span><input data-ope-prop="gap" type="number" min="0" max="200"></label>
                </div>
                <div class="ope-row">
                    <label class="ope-field"><span>Font size</span><input data-ope-prop="fontSize" type="number" min="6" max="200"></label>
                    <label class="ope-field"><span>Font weight</span><input data-ope-prop="fontWeight" min="100" max="900" step="100"></label>
                </div>
                <label class="ope-field"><span>Theme tokens</span>
                    <select data-ope-token>
                        <option value="">Apply token…</option>
                        ${(tokens.colors || []).map((c, i) => `<option value="fill|${esc(c)}" data-token-kind="colors">Colour ${esc(c)}</option>`).join('')}
                        ${(tokens.font_sizes || []).map(v => `<option value="fontSize|${esc(v)}">Type ${esc(v)}</option>`).join('')}
                        ${(tokens.spacing || []).map(v => `<option value="padding|${esc(v)}">Space ${esc(v)}</option>`).join('')}
                        ${(tokens.radii || []).map(v => `<option value="radius|${esc(v)}">Radius ${esc(v)}</option>`).join('')}
                    </select>
                </label>
                <div class="ope-buttons">
                    <button type="button" data-ope-add-frame>Add frame</button>
                    <button type="button" data-ope-add-text>Add text</button>
                    <button type="button" data-ope-group>Group</button>
                    <button type="button" data-ope-delete>Delete</button>
                </div>
            </aside>
        </div>
    </section>`;

    const root = surface.querySelector('.ope-editor');
    const canvas = root.querySelector('[data-ope-canvas]');
    const tree = root.querySelector('[data-ope-tree]');
    const statusEl = root.querySelector('[data-ope-status]');
    const selectionEl = root.querySelector('[data-ope-selection]');
    const sharedImpactEl = root.querySelector('[data-ope-shared-impact]');
    let savedSnapshot = JSON.stringify(history.scene);
    const undoBtn = root.querySelector('[data-ope-undo]');
    const redoBtn = root.querySelector('[data-ope-redo]');
    const saveBtn = root.querySelector('[data-ope-save]');
    const propInputs = [...root.querySelectorAll('[data-ope-prop]')];
    const tokenSelect = root.querySelector('[data-ope-token]');
    const artboardBtns = [...root.querySelectorAll('[data-ope-artboard]')];

    const selectedIds = () => [...selected];
    const frame = () => artboardFor(history.scene, device) || rootFrame(history.scene);
    const setStatus = (message) => { status = message; statusEl.textContent = message; };

    function validate() {
        const current = history.scene;
        if (!rootFrame(current)) return false;
        return true;
    }

    function commit(next, message = '') {
        if (!next) return;
        if (history.commit(next)) {
            setStatus(message);
            onChange(history.scene);
        }
        render();
    }

    function renderTree() {
        const rows = sceneLayerRows(frame());
        tree.replaceChildren(...rows.map(row => {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'ope-tree-row';
            btn.setAttribute('role', 'treeitem');
            btn.setAttribute('aria-level', String(row.depth + 1));
            btn.setAttribute('aria-selected', String(selected.has(row.id)));
            btn.dataset.nodeId = row.id;
            btn.style.paddingLeft = `${6 + Math.min(row.depth, 8) * 12}px`;
            btn.innerHTML = `<em>${esc(row.type.slice(0, 4))}</em><span>${esc(row.name)}</span>`;
            return btn;
        }));
    }

    function renderCanvas() {
        const active = frame();
        if (!active) { canvas.innerHTML = ''; return; }
        const width = Math.max(200, num(active.width, 1440));
        const height = Math.max(200, num(active.height, 900));
        canvas.style.width = `${width}px`;
        canvas.style.height = `${height}px`;
        canvas.style.background = fillOf(active) === 'transparent' ? '#ffffff' : fillOf(active);
        const stageW = Math.max(240, (canvas.parentElement?.clientWidth || 0) - (surface.clientWidth <= 540 ? 24 : 48));
        const fitScale = !actualSize && width > stageW ? Math.max(0.18, Math.min(1, stageW / width)) : 1;
        canvas.style.zoom = String(Number(fitScale.toFixed(3)));
        const index = sceneNodeIndex(active);
        const nodes = [];
        const visit = (node) => {
            for (const child of node.children || []) {
                nodes.push(child);
                visit(child);
            }
        };
        visit(active);
        const isDarkOrAccent = (hex) => {
            const m = /^#([0-9a-f]{6})$/i.exec(String(hex || ''));
            if (!m) return false;
            const v = parseInt(m[1], 16);
            const r = (v >> 16) & 255, g = (v >> 8) & 255, b = v & 255;
            return (0.299 * r + 0.587 * g + 0.114 * b) < 165;
        };
        const parts = nodes.map(node => {
            const abs = index.absOf.get(node.id) || { x: 0, y: 0, width: 0, height: 0 };
            const isPureText = TEXT_TYPES.has(node.type);
            const isInput = Boolean(node.placeholder) || node.componentKind === 'searchbox' || node.componentKind === 'textbox' || node.componentKind === 'input';
            const isButton = node.componentKind === 'button';
            const hasLabel = isPureText || isInput || Boolean(node.characters);
            const selectedCls = selected.has(node.id) ? ' is-selected' : '';
            const rawFill = fillOf(node);
            const bg = isPureText ? 'transparent' : rawFill;
            const color = isPureText
                ? (safeColour(String(node.fills?.[0]?.color || '')) || '#0f172a')
                : (isInput ? '#64748b' : (isDarkOrAccent(rawFill) ? '#ffffff' : '#0f172a'));
            const explicitStroke = node.strokes?.[0]?.color ? `border:${num(node.borderWidth, 1)}px solid ${esc(safeColour(node.strokes[0].color) || '#cbd5e1')};` : '';
            const defaultBorder = !explicitStroke && (isInput || isButton || node.id === 'orders-card') ? 'border:1px solid #cbd5e1;' : '';
            const border = explicitStroke || defaultBorder;
            const padPx = isInput ? '0 12px' : (isButton ? '0 10px' : `${num(node.padding)}px`);
            const justify = isButton ? 'center' : 'flex-start';
            const style = `left:${abs.x}px;top:${abs.y}px;width:${abs.width}px;height:${abs.height}px;background:${esc(bg)};${border}border-radius:${num(node.cornerRadius)}px;font-size:${num(node.fontSize, 14)}px;font-weight:${esc(node.fontWeight || 400)};`;
            const displayText = isInput ? (node.placeholder || node.characters || '') : (node.characters || node.name || '');
            const label = hasLabel
                ? `<span class="ope-node-text" style="color:${esc(color)};justify-content:${justify};padding:${padPx}">${esc(displayText)}</span>`
                : '';
            const handle = selected.size === 1 && selected.has(node.id) ? '<i class="ope-handle" data-ope-resize="se" aria-hidden="true"></i>' : '';
            return `<div class="ope-node${selectedCls}" data-node-id="${esc(node.id)}" data-node-type="${esc(node.type || '')}" style="${style}">${label}${handle}</div>`;
        });
        canvas.innerHTML = parts.join('');
        if (active.assets) nodes.forEach((node,i) => {
            const el = canvas.children[i];
            const asset = active.assets[node.asset];
            const label = el.querySelector('.ope-node-text');
            const edges = ['Top','Right','Bottom','Left'];
            Object.assign(el.style, {opacity:node.opacity??1,background:node.fills?.[0]?.color || 'transparent',
                border:'none',borderRadius:(node.radius || 0)+'px',overflow:node.type==='TEXT'?'visible':'hidden'});
            if (/^data:image\/png;base64,[A-Za-z0-9+/=]+$/.test(asset)) {
                el.style.backgroundImage = 'url('+asset+')';
                el.style.backgroundSize = node.repeat ? 'auto' : '100% 100%';
            }
            if (node.gradient) el.style.backgroundImage = node.gradient;
            if (node.shadow) el.style.boxShadow = node.shadow;
            if (node.blur) el.style.backdropFilter = 'blur(' + node.blur + 'px)';
            node.borders?.forEach((b,j)=>el.style['border'+edges[j]]=b);
            if(label) Object.assign(label.style,{fontFamily:node.fontFamily || 'Arial',
                fontWeight:node.fontWeight || 400,fontSize:(node.fontSize||14)+'px',
                letterSpacing:(node.letterSpacing||0)+'px',textDecoration:node.decoration || 'none',
                textTransform:node.transform || 'none',whiteSpace:node.type==='TEXT' && node.height>1.8*node.fontSize?'normal':'pre',overflow:'visible',
                color:node.color||'#222',padding:node.placeholder?'0 0 0 '+(node.paddingLeft??13)+'px':'0'});
        });
    }

    function renderInspector() {
        const ids = selectedIds();
        const index = indexFor(history.scene, device);
        const node = ids.length === 1 ? index.byId.get(ids[0]) : null;
        selectionEl.textContent = ids.length > 1 ? `${ids.length} layers selected` : (node ? nodeName(node) : 'Select a layer');
        if (sharedImpactEl) {
            const impact = sharedEditImpact(history.scene, ids, { device });
            const sharedSearch = node?.binding === 'orders.search_query';
            const count = textTargets(history.scene, node, device).length;
            sharedImpactEl.textContent = count > 1 ? `Text colour applies to ${count} matching views for this role.` : sharedSearch ? 'Placeholder applies to all customer states on desktop and phone.' : impact.message;
            sharedImpactEl.hidden = !impact.shared && !sharedSearch && count < 2;
        }
        for (const input of propInputs) {
            const key = input.dataset.opeProp;
            input.disabled = !node && ids.length === 0;
            input.closest('label').hidden = key === 'text' && node?.componentKind === 'searchbox'
                || key === 'placeholder' && node?.componentKind !== 'searchbox' && node?.placeholder === undefined;
            if (key === 'text') input.value = node?.characters || node?.name || '';
            else if (key === 'placeholder') input.value = node?.placeholder || '';
            else if (key === 'fill') input.value = inspectorColour(node);
            else if (key === 'border') input.value = safeColour(String(node?.strokes?.[0]?.color || '')) || '#cbd5e1';
            else if (key === 'borderWidth') input.value = String(node?.borderWidth ?? '');
            else if (key === 'radius') input.value = String(node?.cornerRadius ?? '');
            else if (key === 'padding') input.value = String(node?.padding ?? '');
            else if (key === 'gap') input.value = String(node?.gap ?? '');
            else if (key === 'fontSize') input.value = String(node?.fontSize ?? '');
            else if (key === 'fontWeight') input.value = String(node?.fontWeight ?? '');
        }
        if (tokenSelect) tokenSelect.value = '';
        undoBtn.disabled = !history.canUndo || busy;
        redoBtn.disabled = !history.canRedo || busy;
        saveBtn.disabled = busy || !validate();
        for (const btn of artboardBtns) btn.setAttribute('aria-pressed', String(btn.dataset.opeArtboard === device));
    }

    function render() {
        renderTree();
        renderCanvas();
        renderInspector();
    }

    function select(id, additive = false) {
        selected = new Set(selectNode([...selected], id, additive));
        activeId = id || null;
        render();
    }

    function patchSelection(props) {
        if (!selected.size) return;
        commit(applyNodeProps(history.scene, selectedIds(), props, { device, tokens }));
    }

    tree.addEventListener('click', (event) => {
        const row = event.target.closest('[data-node-id]');
        if (!row) return;
        select(row.dataset.nodeId, event.shiftKey || event.metaKey || event.ctrlKey);
    });
    tree.addEventListener('keydown', (event) => {
        const delta = { ArrowDown: 1, ArrowUp: -1 }[event.key];
        if (!delta) return;
        event.preventDefault();
        const rows = sceneLayerRows(frame());
        const nextId = nextSceneLayerId(rows, activeId, delta);
        if (nextId) { select(nextId); tree.querySelector(`[data-node-id="${CSS.escape(nextId)}"]`)?.focus(); }
    });

    let drag = null;
    canvas.addEventListener('pointerdown', (event) => {
        const handle = event.target.closest?.('[data-ope-resize]');
        const target = event.target.closest?.('[data-node-id]');
        if (!target) { if (!event.shiftKey) select(null); return; }
        const id = target.dataset.nodeId;
        if (handle) {
            if (busy) return;
            event.preventDefault();
            event.stopPropagation();
            const index = indexFor(history.scene, device);
            const node = index.byId.get(id);
            if (!node) return;
            handle.setPointerCapture?.(event.pointerId);
            drag = { mode: 'resize', id, startX: event.clientX, startY: event.clientY, width: num(node.width), height: num(node.height), handle };
            return;
        }
        if (event.shiftKey || event.metaKey || event.ctrlKey) select(id, true);
        else if (!selected.has(id)) select(id);
        else { activeId = id; renderInspector(); }
        if (busy) return;
        event.preventDefault();
        drag = { mode: 'move', startX: event.clientX, startY: event.clientY, moved: false, ids: selectedIds() };
    });
    canvas.addEventListener('pointermove', (event) => {
        if (!drag) return;
        if (drag.mode === 'resize') {
            const dx = (event.clientX - drag.startX) / Number(canvas.style.zoom || 1);
            const dy = (event.clientY - drag.startY) / Number(canvas.style.zoom || 1);
            const handle = canvas.querySelector(`[data-node-id="${CSS.escape(drag.id)}"] [data-ope-resize]`);
            if (handle) handle.style.transform = `translate(${dx}px, ${dy}px)`;
            return;
        }
        if (Math.hypot(event.clientX - drag.startX, event.clientY - drag.startY) > 2) drag.moved = true;
    });
    canvas.addEventListener('pointerup', (event) => {
        if (!drag) return;
        const active = drag;
        drag = null;
        if (active.mode === 'resize') {
            const dx = (event.clientX - active.startX) / Number(canvas.style.zoom || 1);
            const dy = (event.clientY - active.startY) / Number(canvas.style.zoom || 1);
            if (Math.abs(dx) < 2 && Math.abs(dy) < 2) { render(); return; }
            commit(resizeNode(history.scene, active.id, { width: active.width + dx, height: active.height + dy }, { device }));
            return;
        }
        const dx = (event.clientX - active.startX) / Number(canvas.style.zoom || 1);
        const dy = (event.clientY - active.startY) / Number(canvas.style.zoom || 1);
        if (!active.moved || (Math.abs(dx) < 2 && Math.abs(dy) < 2)) return;
        commit(moveNodes(history.scene, active.ids, dx, dy, { device }), 'Moved');
    });
    canvas.addEventListener('pointercancel', () => { drag = null; render(); });
    canvas.addEventListener('dblclick', (event) => {
        const target = event.target.closest?.('[data-node-id]');
        if (!target || busy) return;
        const id = target.dataset.nodeId;
        const index = indexFor(history.scene, device);
        const node = index.byId.get(id);
        if (!node || !(TEXT_TYPES.has(node.type) || node.characters)) return;
        event.preventDefault();
        event.stopPropagation();
        select(id);
        const textEl = target.querySelector('.ope-node-text') || target;
        startSceneTextEdit({
            textEl,
            value: node.characters || node.name || '',
            onCommit: (value) => {
                const next = applySceneText(node, value);
                if (next) commit(applyNodeProps(history.scene, [id], { text: value }, { device, tokens }), 'Edited text');
                render();
            },
        });
    });
    canvas.addEventListener('keydown', (event) => {
        if (/^(INPUT|TEXTAREA|SELECT)$/.test(event.target?.tagName || '')) return;
        const mod = event.metaKey || event.ctrlKey;
        if (mod && event.key.toLowerCase() === 'z') {
            event.preventDefault();
            if (event.shiftKey) redo(); else undo();
            return;
        }
        if (event.key === 'Delete' || event.key === 'Backspace') {
            if (!selected.size) return;
            event.preventDefault();
            commit(deleteNodes(history.scene, selectedIds(), { device }));
            selected.clear();
            render();
            return;
        }
        const step = event.shiftKey ? 1 : SNAP_GRID;
        const deltas = { ArrowLeft: [-step, 0], ArrowRight: [step, 0], ArrowUp: [0, -step], ArrowDown: [0, step] };
        const delta = deltas[event.key];
        if (delta && selected.size) {
            event.preventDefault();
            commit(moveNodes(history.scene, selectedIds(), delta[0], delta[1], { device, snap: false }));
        }
    });

    for (const btn of artboardBtns) {
        btn.onclick = () => {
            device = btn.dataset.opeArtboard;
            if (device === 'phone') history.commit(ensureArtboard(history.scene, 'phone'));
            selected.clear();
            render();
        };
    }
    for (const btn of root.querySelectorAll('[data-ope-align]')) {
        btn.onclick = () => {
            if (!selected.size) return;
            commit(alignNodes(history.scene, selectedIds(), btn.dataset.opeAlign, { device }), `Aligned ${btn.dataset.opeAlign}`);
        };
    }
    for (const input of propInputs) {
        input.addEventListener('change', () => {
            if (!selected.size) return;
            const key = input.dataset.opeProp;
            const value = input.value;
            if (key === 'text') patchSelection({ text: value });
            else if (key === 'placeholder') patchSelection({ placeholder: value });
            else if (key === 'fill') patchSelection({ fill: value });
            else if (key === 'border') patchSelection({ border: value });
            else patchSelection({ [key]: value === '' ? undefined : Number(value) });
        });
    }
    if (tokenSelect) {
        tokenSelect.addEventListener('change', () => {
            const [key, value] = tokenSelect.value.split('|');
            if (!key || value === undefined || !selected.size) return;
            patchSelection(key === 'fill' ? { fill: value } : { [key]: value });
        });
    }
    root.querySelector('[data-ope-add-frame]').onclick = () => {
        const id = `frame-${Date.now().toString(36)}`;
        const parentId = [...selected][0] || (frame()?.id ?? null);
        commit(addNodeToFrame(history.scene, parentId, { id, type: 'FRAME', name: 'Frame', width: 320, height: 180, fills: [{ type: 'SOLID', color: '#f1f5f9' }] }, { device }), 'Added frame');
        select(id);
    };
    root.querySelector('[data-ope-add-text]').onclick = () => {
        const id = `text-${Date.now().toString(36)}`;
        const parentId = [...selected][0] || (frame()?.id ?? null);
        commit(addNodeToFrame(history.scene, parentId, { id, type: 'TEXT', name: 'Text', characters: 'New text', width: 160, height: 32, fontSize: 16, fills: [{ type: 'SOLID', color: '#0f172a' }] }, { device }), 'Added text');
        select(id);
    };
    root.querySelector('[data-ope-group]').onclick = () => {
        if (selected.size < 2) return;
        const next = groupNodes(history.scene, selectedIds(), { device });
        commit(next, 'Grouped in frame');
        selected.clear();
        render();
    };
    root.querySelector('[data-ope-delete]').onclick = () => {
        if (!selected.size) return;
        commit(deleteNodes(history.scene, selectedIds(), { device }), 'Deleted');
        selected.clear();
        render();
    };

    function undo() {
        if (busy) return;
        const next = history.undo();
        if (!next) return;
        selected.clear();
        setStatus('Undo');
        onChange(history.scene);
        render();
    }
    function redo() {
        if (busy) return;
        const next = history.redo();
        if (!next) return;
        selected.clear();
        setStatus('Redo');
        onChange(history.scene);
        render();
    }
    undoBtn.onclick = undo;
    redoBtn.onclick = redo;
    saveBtn.onclick = async () => {
        if (busy || !validate() || !api?.saveScene) return;
        busy = true;
        setStatus('Saving…');
        renderInspector();
        try {
            const res = await api.saveScene(history.scene, currentRevision);
            currentRevision = Number(res.revision || currentRevision + 1);
            const savedScene = res.scene ? clone(res.scene) : history.scene;
            history.replacePresent(savedScene);
            savedSnapshot = JSON.stringify(history.scene);
            setStatus(`Saved · revision ${currentRevision}`);
            onSaved(savedScene, currentRevision, res);
        } catch (error) {
            setStatus(error.status === 409
                ? `Save conflict: revision ${error.current_revision ?? '?'} is newer. Your edits are kept.`
                : (error.message || 'Could not save the page.'));
        } finally {
            busy = false;
            renderInspector();
        }
    };
    const scaleButton = root.querySelector('[data-ope-scale]');
    scaleButton.onclick = () => {
        actualSize = !actualSize;
        scaleButton.textContent = actualSize ? 'Fit' : 'Actual size';
        renderCanvas();
    };
    root.querySelector('[data-ope-close]').onclick = () => onClose(history.scene);

    render();
    return {
        get scene() { return history.scene; },
        get revision() { return currentRevision; },
        get dirty() { return JSON.stringify(history.scene) !== savedSnapshot; },
        undo,
        redo,
        select,
        destroy() { surface.innerHTML = ''; },
    };
}
