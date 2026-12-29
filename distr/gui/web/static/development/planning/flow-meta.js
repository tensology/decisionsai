// Interfaces node metadata ("sidecar"), one per item: the LAST non-empty line of the item.
//   wire:    # decisions-flow: {"nodes":{"<screen id>":{"image":"17","links":{"saved":"on save"},"note":"…","shape":"diamond"}},"v":1}
//   mermaid: %% decisions-flow: {…}          (Mermaid shapes are native: the sidecar holds image / note / links only)
// Both are comment lines: the wire parser, renderer, server validator and Mermaid ignore them. This module only
// ever rewrites that last line (and, when metadata is first attached to a wire screen without id=, that screen's
// `screen` line); the "#|" page-description lines are never touched. Pure functions, no DOM (node-testable).
export const SHAPES = ['page', 'rectangle', 'square', 'circle', 'oval', 'diamond'];
export const FRAME_COLORS = ['slate', 'orange', 'blue', 'green', 'violet', 'amber'];
export const MAX_FRAMES = 50;
export const MAX_PORTALS = 40;
export const NOTE_LIMIT = 2000;
export const LINK_LABEL_LIMIT = 120;
export const META_LIMIT_BYTES = 16 * 1024;
const PREFIX = { wire: '# decisions-flow:', mermaid: '%% decisions-flow:' };
const ID = /^[A-Za-z][\w-]{0,63}$/;
const FIELDS = ['shape', 'image', 'note', 'links', 'state', 'start_s', 'end_s', 'start_frame', 'mid_frame', 'end_frame', 'end_hold', 'model', 'refs', 'source', 'order', 'media_path', 'source_start', 'muted', 'volume', 'camera_keyframes'];

export const sidecarPrefix = (format) => PREFIX[format] || null;
const isSidecar = (line, format) => Boolean(PREFIX[format]) && line.trim().startsWith(PREFIX[format]);

// Stable, compact JSON: keys sorted at every level (diffs stay small, writes are deterministic).
export function stableJson(value) {
    if (Array.isArray(value)) return `[${value.map(stableJson).join(',')}]`;
    if (value && typeof value === 'object') return `{${Object.keys(value).sort().map((k) => `${JSON.stringify(k)}:${stableJson(value[k])}`).join(',')}}`;
    return JSON.stringify(value);
}

export function cleanFrames(frames) {
    if (!Array.isArray(frames)) return [];
    const out = [];
    const seen = new Set();
    for (const raw of frames) {
        if (out.length >= MAX_FRAMES) break;
        if (!raw || typeof raw !== 'object') continue;
        const id = String(raw.id || '').trim();
        if (!ID.test(id) || seen.has(id)) continue;
        const x = Number(raw.x), y = Number(raw.y), w = Number(raw.w), h = Number(raw.h);
        if (!Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(w) || !Number.isFinite(h) || w < 40 || h < 40) continue;
        seen.add(id);
        const frame = {
            id,
            title: String(raw.title || 'Group').trim().slice(0, 80) || 'Group',
            x: Math.round(x),
            y: Math.round(y),
            w: Math.round(w),
            h: Math.round(h),
        };
        if (FRAME_COLORS.includes(raw.color) && raw.color !== 'slate') frame.color = raw.color;
        if (Number.isInteger(raw.order) && raw.order >= 0 && raw.order <= 9999) frame.order = raw.order;
        if (raw.collapsed === true) frame.collapsed = true;
        out.push(frame);
    }
    return out;
}

export function cleanPortals(portals) {
    if (!Array.isArray(portals)) return [];
    const out = [];
    const seen = new Set();
    for (const raw of portals) {
        if (out.length >= MAX_PORTALS) break;
        if (!raw || typeof raw !== 'object') continue;
        const id = String(raw.id || '').trim();
        const fromKey = String(raw.fromKey || '').trim();
        const toKey = String(raw.toKey || '').trim();
        if (!ID.test(id) || seen.has(id) || !ID.test(fromKey) || !ID.test(toKey) || fromKey === toKey) continue;
        seen.add(id);
        const portal = {
            id,
            name: String(raw.name || 'Link').trim().slice(0, 60) || 'Link',
            fromKey,
            toKey,
        };
        if (FRAME_COLORS.includes(raw.color) && raw.color !== 'slate') portal.color = raw.color;
        out.push(portal);
    }
    return out;
}

// -> { nodes, frames, portals, body, error }. body = the content without the sidecar line and its trailing blank lines.
// A malformed sidecar is ignored (defaults render) and reported in `error`; it is never thrown.
export function readSidecar(content, format) {
    const text = String(content ?? '');
    const empty = { nodes: {}, frames: [], portals: [], body: text, error: '' };
    if (!PREFIX[format] || !text.includes(PREFIX[format])) return empty;
    const lines = text.split('\n');
    const hits = lines.map((line, i) => (isSidecar(line, format) ? i : -1)).filter((i) => i >= 0);
    if (!hits.length) return empty;
    let last = lines.length - 1;
    while (last >= 0 && !lines[last].trim()) last -= 1;
    if (hits.length > 1 || hits[0] !== last) return { ...empty, error: hits.length > 1 ? 'Only one flow metadata line is allowed.' : 'The flow metadata line must be the last line of the item.' };
    const body = trimEnd(lines.slice(0, last)).join('\n');
    try {
        const data = JSON.parse(lines[last].trim().slice(PREFIX[format].length).trim());
        if (!data || typeof data !== 'object' || data.v !== 1 || (data.nodes && typeof data.nodes !== 'object')) throw new Error('bad');
        return {
            nodes: cleanNodes(data.nodes || {}, format),
            frames: cleanFrames(data.frames),
            portals: cleanPortals(data.portals),
            body: body ? `${body}\n` : '',
            error: '',
        };
    } catch { return { ...empty, error: 'Flow metadata is not valid JSON.' }; }
}

function trimEnd(lines) { const out = lines.slice(); while (out.length && !out[out.length - 1].trim()) out.pop(); return out; }

function cleanNodes(nodes, format) {
    const out = {};
    for (const [key, meta] of Object.entries(nodes || {})) {
        if (!ID.test(key) || !meta || typeof meta !== 'object') continue;
        const node = cleanNode(meta, format);
        if (Object.keys(node).length) out[key] = node;
    }
    return out;
}

function cleanNode(meta, format) {
    const node = {};
    if (format === 'wire' && SHAPES.includes(meta.shape) && meta.shape !== 'page') node.shape = meta.shape;
    if (meta.image != null && /^[1-9]\d{0,15}$/.test(String(meta.image))) node.image = String(meta.image);
    if (typeof meta.note === 'string' && meta.note.trim()) node.note = meta.note.slice(0, NOTE_LIMIT);
    if (meta.start_s != null && Number.isFinite(Number(meta.start_s)) && Number(meta.start_s) >= 0) node.start_s = Number(meta.start_s);
    if (meta.end_s != null && Number.isFinite(Number(meta.end_s)) && Number(meta.end_s) >= 0) node.end_s = Number(meta.end_s);
    if (format === 'wire') {
        for (const field of ['start_frame', 'mid_frame', 'end_frame']) {
            if (typeof meta[field] === 'string' && ID.test(meta[field])) node[field] = meta[field];
        }
        if (Number.isFinite(meta.end_hold) && meta.end_hold >= 0 && meta.end_hold <= 0.95) node.end_hold = meta.end_hold;
        if (typeof meta.media_path === 'string' && meta.media_path.trim() && !meta.media_path.includes('..') && !meta.media_path.includes('\\')) {
            node.media_path = meta.media_path.trim().slice(0, 260);
        }
        if (meta.source_start != null && Number.isFinite(Number(meta.source_start)) && Number(meta.source_start) >= 0) {
            node.source_start = Number(meta.source_start);
        }
        if (typeof meta.muted === 'boolean') node.muted = meta.muted;
        if (meta.volume != null && Number.isFinite(Number(meta.volume)) && Number(meta.volume) >= 0 && Number(meta.volume) <= 2) {
            node.volume = Number(meta.volume);
        }
        if (Array.isArray(meta.camera_keyframes) && meta.camera_keyframes.length) {
            node.camera_keyframes = meta.camera_keyframes
                .filter((k) => k && typeof k === 'object')
                .slice(0, 32)
                .map((k) => ({
                    t: Math.max(0, Number(k.t) || 0),
                    zoom: Math.max(1, Math.min(3, Number(k.zoom) || 1)),
                    x: Math.max(0, Math.min(100, k.x != null ? Number(k.x) : 50)),
                    y: Math.max(0, Math.min(100, k.y != null ? Number(k.y) : 50)),
                }));
        }
    }
    // Storyboard shots: a 1-5 `rating` saved by an earlier version is kept as is (nothing writes it any more), the board's
    // manual frame order, and the Assets-pool slots linked to the shot (`refs`, ids only - the assets themselves are never copied).
    if (Number.isInteger(meta.rating) && meta.rating >= 1 && meta.rating <= 5) node.rating = meta.rating;
    if (typeof meta.source === 'string' && /^\d{1,9}:[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(meta.source)) node.source = meta.source;
    if (Array.isArray(meta.refs)) {
        const eligible = meta.refs.filter((id) => typeof id === 'string'
            && (/^[A-Za-z0-9_-]{1,40}$/.test(id) || (id.startsWith('image:') && ID.test(id.slice(6)))));
        const refs = [...new Set(eligible)].slice(0, 12);
        if (refs.length || (format === 'wire' && !meta.refs.length)) node.refs = refs;
    }
    if (Number.isInteger(meta.order) && meta.order >= 0 && meta.order <= 9999) node.order = meta.order;
    if (typeof meta.model === 'string' && meta.model.trim()) node.model = meta.model.trim().slice(0, 120);
    if (meta.state === 'changed' || meta.state === 'deleted' || meta.state === 'normal') node.state = meta.state;
    if (meta.links && typeof meta.links === 'object') {
        const links = {};
        for (const [target, label] of Object.entries(meta.links)) if (ID.test(target)) links[target] = String(label ?? '').slice(0, LINK_LABEL_LIMIT);
        if (Object.keys(links).length) node.links = links;
    }
    return node;
}

// Replace (or remove, when `nodes`, `frames`, and `portals` are empty) the sidecar line. Keys sorted; always the last non-empty line.
export function writeSidecar(content, format, nodes, frames = [], portals = []) {
    if (!PREFIX[format]) throw new Error('Flow metadata is only supported for page outlines and Mermaid flows.');
    const lines = trimEnd(String(content ?? '').split('\n').filter((line) => !isSidecar(line, format)));
    const clean = cleanNodes(nodes, format);
    const cleanedFrames = cleanFrames(frames);
    const cleanedPortals = cleanPortals(portals);
    if (!Object.keys(clean).length && !cleanedFrames.length && !cleanedPortals.length) return lines.length ? `${lines.join('\n')}\n` : '';
    const payload = { v: 1, nodes: clean };
    if (cleanedFrames.length) payload.frames = cleanedFrames;
    if (cleanedPortals.length) payload.portals = cleanedPortals;
    const json = stableJson(payload);
    if (new TextEncoder().encode(json).length > META_LIMIT_BYTES) throw new Error('Flow metadata is larger than 16 KB.');
    return `${lines.join('\n')}\n${PREFIX[format]} ${json}\n`;
}

// Node keys present in the source: wire screen id= attributes; Mermaid node ids.
export function nodeIds(content, format) {
    const lines = String(content ?? '').split('\n').filter((line) => !isSidecar(line, format));
    const ids = [];
    const add = (id) => { if (ID.test(id) && !ids.includes(id)) ids.push(id); };
    if (format === 'wire') {
        for (const line of lines) { const m = /^\s*screen\b(.*)$/.exec(line); if (m) { const id = /(?:^|\s)id=([A-Za-z][\w-]{0,63})(?=\s|$)/.exec(m[1]); if (id) add(id[1]); } }
    } else if (format === 'mermaid') {
        const KEYWORDS = new Set(['flowchart', 'graph', 'subgraph', 'end', 'style', 'classDef', 'class', 'click', 'linkStyle', 'direction', 'TD', 'TB', 'BT', 'LR', 'RL']);
        for (const line of lines) {
            const t = line.trim();
            if (!t || t.startsWith('%%') || /^(style|classDef|class|click|linkStyle|direction)\b/.test(t)) continue;
            const stripped = t.replace(/\|[^|]*\|/g, ' ').replace(/(\[[^\]]*\]|\([^)]*\)|\{[^}]*\}|(?<=\w)>[^\]]*\]|"[^"]*")/g, ' ');
            for (const token of stripped.match(/[A-Za-z][\w-]{0,63}/g) || []) if (!KEYWORDS.has(token) && !/^(?:-|o|x)$/.test(token)) add(token);
        }
    }
    return ids;
}

export function slugId(label, taken = []) {
    const base = (String(label || 'page').normalize('NFKD').replace(/[^\w\s-]/g, '').trim().toLowerCase().replace(/[\s_]+/g, '-').replace(/-+/g, '-').replace(/^[^a-z]+/, '') || 'page').slice(0, 56);
    const used = new Set(taken);
    if (!used.has(base)) return base;
    for (let n = 2; ; n += 1) if (!used.has(`${base}-${n}`)) return `${base}-${n}`;
}

// Give the screen on 1-based source `line` an id= (slug of its label, unique) if it has none.
export function ensureScreenId(content, line) {
    const lines = String(content ?? '').split('\n');
    const at = line - 1;
    const m = /^(\s*screen\b)(.*)$/.exec(lines[at] || '');
    if (!m) throw new Error('This node is not a page in the outline.');
    const existing = /(?:^|\s)id=([A-Za-z][\w-]{0,63})(?=\s|$)/.exec(m[2]);
    if (existing) return { content: lines.join('\n'), id: existing[1], added: false };
    const label = /"([^"]*)"/.exec(m[2])?.[1] || /^\s*([^\s=]+)(?=\s|$)/.exec(m[2])?.[1] || 'page';
    const id = slugId(label, nodeIds(content, 'wire'));
    const quoted = /^(\s*"[^"]*")(.*)$/.exec(m[2]);
    lines[at] = quoted ? `${m[1]}${quoted[1]} id=${id}${quoted[2]}` : `${m[1]}${m[2].replace(/\s+$/, '')} id=${id}`;
    return { content: lines.join('\n'), id, added: true };
}

// The one writer used by the UI: apply `patch` to node `key` (null fields remove), prune orphan keys,
// rewrite the sidecar. For wire screens without id=, pass { screenLine } and the id is added in the same text.
export function updateNodeMeta(content, format, { key = null, screenLine = null, patch = {} } = {}) {
    let text = String(content ?? '');
    let id = key;
    if (!id && format === 'wire' && screenLine) ({ content: text, id } = ensureScreenId(text, screenLine));
    if (!id || !ID.test(id)) throw new Error('This node needs an id before it can hold metadata.');
    const { nodes, frames, portals } = readSidecar(text, format);
    const node = { ...(nodes[id] || {}) };
    for (const field of FIELDS) if (Object.hasOwn(patch, field)) { if (patch[field] == null || patch[field] === '') delete node[field]; else node[field] = patch[field]; }
    if (format === 'mermaid' && Object.hasOwn(patch, 'shape')) throw new Error('Node shapes for Mermaid flows are set in the diagram itself, not in flow metadata.');
    if (node.note && node.note.length > NOTE_LIMIT) throw new Error(`A node note can be at most ${NOTE_LIMIT} characters.`);
    if (node.shape && !SHAPES.includes(node.shape)) throw new Error(`Unknown node shape "${node.shape}". Use ${SHAPES.slice(0, -1).join(', ')} or diamond.`);
    const present = new Set(nodeIds(text, format));
    const next = {};
    for (const [k, v] of Object.entries({ ...nodes, [id]: node })) if (present.has(k)) next[k] = v;   // orphan keys pruned
    const pruned = Object.keys(nodes).filter((k) => !present.has(k));
    return { content: writeSidecar(text, format, next, frames, portals), id, pruned };
}

export function updateFramesMeta(content, format, frames = []) {
    const text = String(content ?? '');
    const { nodes, portals } = readSidecar(text, format);
    return writeSidecar(text, format, nodes, frames, portals);
}

export function updatePortalsMeta(content, format, portals = []) {
    const text = String(content ?? '');
    const { nodes, frames } = readSidecar(text, format);
    return writeSidecar(text, format, nodes, frames, portals);
}

// N6 "rename id" (wire only): rewrite the screen's id= and the sidecar key together, plus any sidecar link
// that targets the old id, in one text (one revision). Mermaid ids live in the diagram itself: not offered.
export function renameNodeId(content, format, from, to) {
    if (format !== 'wire') throw new Error('Node ids can only be renamed on page outlines.');
    if (!ID.test(String(to || ''))) throw new Error('Use a letter first, then letters, digits, - or _ (max 64).');
    if (from === to) return { content: String(content ?? ''), id: to };
    const ids = nodeIds(content, 'wire');
    if (!ids.includes(from)) throw new Error(`No page has id ${from}.`);
    if (ids.includes(to)) throw new Error(`Another page already uses id ${to}.`);
    const re = new RegExp(`(^\\s*screen\\b.*?(?:^|\\s)id=)${from.replace(/[-]/g, '\\-')}(?=\\s|$)`);
    const lines = String(content ?? '').split('\n').map((line) => (/^\s*screen\b/.test(line) && re.test(line) ? line.replace(re, `$1${to}`) : line));
    const { nodes, frames, portals } = readSidecar(content, 'wire');
    const next = {};
    for (const [key, meta] of Object.entries(nodes)) {
        const copy = { ...meta };
        if (copy.links && Object.hasOwn(copy.links, from)) { const links = {}; for (const [t, l] of Object.entries(copy.links)) links[t === from ? to : t] = l; copy.links = links; }
        next[key === from ? to : key] = copy;
    }
    const nextPortals = portals.map((p) => ({
        ...p,
        fromKey: p.fromKey === from ? to : p.fromKey,
        toKey: p.toKey === from ? to : p.toKey,
    }));
    const text = lines.join('\n');
    return { content: (Object.keys(nodes).length || frames.length || nextPortals.length) ? writeSidecar(text, 'wire', next, frames, nextPortals) : text, id: to };
}
