// Generative boards: a board type inside a storyboard plan. A node sandbox (prompt, image, video, LLM, compare):
// place nodes, wire an output to an input, and the graph is saved in the board's own text. Written from scratch for
// DecisionsAI. Nothing here runs a model by itself: Run always shows the catalog cost first and needs a Confirm, and the
// actual call is the host's (/regenerate-frame for image nodes, /generative-run for video and LLM nodes).
import { esc } from './canvas-chrome.js?v=20261103-ifaces3';
import { timeOptions, rangeMax, costText } from './shot-modal.js?v=20270110-lepton1';

const MARK = '# decisions-board: generative';
const MAIN_MARK = '# decisions-board-main: true';
const DURATION_MARK = '# decisions-board-duration: ';
const MARKERS_MARK = '# decisions-board-markers: ';
const LAYERS_MARK = '# decisions-board-layers: ';
const ORDER_MARK = '# decisions-board-order: ';
const TICKET_MARK = '# decisions-board-ticket: ';
const GRAPH = '# decisions-graph: ';
export const NODE_KINDS = {
    prompt: { label: 'Prompt', input: false, output: true },
    image: { label: 'Image', input: true, output: true },
    video: { label: 'Video', input: true, output: true },
    audio: { label: 'Audio', input: true, output: true },
    llm: { label: 'LLM', input: true, output: true },
    compare: { label: 'Compare', input: true, output: false },
};
const NODE_W = 220, NODE_H = 150, STAGE_W = 3200, STAGE_H = 2000;
const ID = /^n\d{1,6}$/;
const lines = (content) => String(content || '').split('\n');

// ---- board text <-> graph ------------------------------------------------------------------------------------
export const isGenerativeContent = (content) => lines(content).some((l) => l.trim() === MARK);
export const isMainBoardContent = (content) => lines(content).some((l) => l.trim() === MAIN_MARK);

export function readBoardDuration(content) {
    const line = lines(content).find((l) => l.startsWith(DURATION_MARK));
    if (!line) return null;
    const val = Number(line.slice(DURATION_MARK.length).trim());
    return Number.isFinite(val) && val > 0 ? Math.round(val * 100) / 100 : null;
}

export function setBoardDuration(content, seconds) {
    const rest = lines(content).filter((l) => !l.startsWith(DURATION_MARK));
    while (rest.length && !rest[0].trim()) rest.shift();
    const val = Number(seconds);
    if (!Number.isFinite(val) || val <= 0) return rest.join('\n').replace(/\n*$/, '\n');
    const clean = Math.round(Math.min(24 * 60 * 60, val) * 100) / 100;
    return [`${DURATION_MARK}${clean}`, ...rest].join('\n').replace(/\n*$/, '\n');
}

export function readBoardMarkers(content) {
    const line = lines(content).find((l) => l.startsWith(MARKERS_MARK));
    if (!line) return [];
    try {
        const parsed = JSON.parse(line.slice(MARKERS_MARK.length));
        return Array.isArray(parsed) ? parsed : [];
    } catch { return []; }
}

export function setBoardMarkers(content, markers) {
    const rest = lines(content).filter((l) => !l.startsWith(MARKERS_MARK));
    while (rest.length && !rest[0].trim()) rest.shift();
    const list = Array.isArray(markers) ? markers : [];
    if (!list.length) return rest.join('\n').replace(/\n*$/, '\n');
    return [`${MARKERS_MARK}${JSON.stringify(list)}`, ...rest].join('\n').replace(/\n*$/, '\n');
}

export function readBoardLayers(content) {
    const line = lines(content).find((l) => l.startsWith(LAYERS_MARK));
    if (!line) return [];
    try {
        const parsed = JSON.parse(line.slice(LAYERS_MARK.length));
        return Array.isArray(parsed) ? parsed : [];
    } catch { return []; }
}

export function setBoardLayers(content, layers) {
    const rest = lines(content).filter((l) => !l.startsWith(LAYERS_MARK));
    while (rest.length && !rest[0].trim()) rest.shift();
    const list = Array.isArray(layers) ? layers : [];
    if (!list.length) return rest.join('\n').replace(/\n*$/, '\n');
    return [`${LAYERS_MARK}${JSON.stringify(list)}`, ...rest].join('\n').replace(/\n*$/, '\n');
}

export function setBoardMain(content, isMain) {
    const rest = lines(content).filter((l) => l.trim() !== MAIN_MARK);
    while (rest.length && !rest[0].trim()) rest.shift();
    if (!isMain) return rest.join('\n').replace(/\n*$/, '\n');
    return [MAIN_MARK, ...rest].join('\n').replace(/\n*$/, '\n');
}

export function readBoardOrder(content) {
    const line = lines(content).find((l) => l.startsWith(ORDER_MARK));
    if (!line) return null;
    const n = Number(line.slice(ORDER_MARK.length).trim());
    return Number.isFinite(n) ? n : null;
}

export function setBoardOrder(content, order) {
    const rest = lines(content).filter((l) => !l.startsWith(ORDER_MARK));
    while (rest.length && !rest[0].trim()) rest.shift();
    if (order == null || !Number.isFinite(Number(order))) return rest.join('\n').replace(/\n*$/, '\n');
    return [`${ORDER_MARK}${Math.round(Number(order))}`, ...rest].join('\n').replace(/\n*$/, '\n');
}

export function readBoardTicket(content) {
    const line = lines(content).find((l) => l.startsWith(TICKET_MARK));
    if (!line) return null;
    const n = Number(line.slice(TICKET_MARK.length).trim());
    return Number.isInteger(n) && n > 0 ? n : null;
}

export function setBoardTicket(content, ticketId) {
    const rest = lines(content).filter((l) => !l.startsWith(TICKET_MARK));
    while (rest.length && !rest[0].trim()) rest.shift();
    const n = Number(ticketId);
    if (!Number.isInteger(n) || n <= 0) return rest.join('\n').replace(/\n*$/, '\n');
    return [`${TICKET_MARK}${n}`, ...rest].join('\n').replace(/\n*$/, '\n');
}

export function sortStoryboards(boards) {
    return [...(Array.isArray(boards) ? boards : [])].sort((a, b) => {
        const oa = readBoardOrder(a?.content || '');
        const ob = readBoardOrder(b?.content || '');
        if (oa != null && ob != null && oa !== ob) return oa - ob;
        if (oa != null && ob == null) return -1;
        if (oa == null && ob != null) return 1;
        const ma = isMainBoardContent(a?.content || '') ? 0 : 1;
        const mb = isMainBoardContent(b?.content || '') ? 0 : 1;
        if (ma !== mb) return ma - mb;
        return String(a?.title || '').localeCompare(String(b?.title || ''), undefined, { numeric: true, sensitivity: 'base' });
    });
}

export function cleanGraph(raw) {
    const nodes = [];
    const seen = new Set();
    for (const n of Array.isArray(raw?.nodes) ? raw.nodes : []) {
        if (!n || !ID.test(String(n.id)) || seen.has(n.id) || !NODE_KINDS[n.kind] || nodes.length >= 200) continue;
        seen.add(n.id);
        const node = { id: n.id, kind: n.kind, x: Math.max(0, Math.min(STAGE_W - NODE_W, Math.round(Number(n.x) || 0))), y: Math.max(0, Math.min(STAGE_H - NODE_H, Math.round(Number(n.y) || 0))) };
        if (typeof n.title === 'string' && n.title.trim()) node.title = n.title.trim().slice(0, 80);
        if (typeof n.text === 'string' && n.text.trim()) node.text = n.text.slice(0, 4000);
        if (typeof n.model === 'string' && n.model.trim()) node.model = n.model.trim().slice(0, 120);
        if (n.kind === 'llm' && typeof n.output_text === 'string' && n.output_text.trim()) node.output_text = n.output_text.slice(0, 8000);
        if (n.output && typeof n.output.key === 'string' && /^[A-Za-z0-9._-]{1,120}$/.test(n.output.key)) {
            node.output = {
                key: n.output.key,
                ...(typeof n.output.at === 'string' ? { at: n.output.at.slice(0, 40) } : {}),
                ...(Number.isFinite(Number(n.output.duration_s)) && Number(n.output.duration_s) > 0 ? { duration_s: Math.round(Number(n.output.duration_s) * 100) / 100 } : {}),
            };
        }
        const inputs = (Array.isArray(n.shot_inputs) ? n.shot_inputs : [])
            .filter((s) => s && Number.isInteger(s.board) && typeof s.shot === 'string' && /^[A-Za-z][A-Za-z0-9_-]{0,63}$/.test(s.shot))
            .slice(0, 12).map((s) => ({ board: s.board, shot: s.shot }));
        if (inputs.length) node.shot_inputs = inputs;
        nodes.push(node);
    }
    const wires = [];
    // Older boards saved their connections as `edges`; read both, and keep writing `wires`.
    const saved = [...(Array.isArray(raw?.wires) ? raw.wires : []), ...(Array.isArray(raw?.edges) ? raw.edges : [])];
    for (const w of saved) {
        if (!w || !seen.has(w.from) || !seen.has(w.to) || w.from === w.to || wires.length >= 400) continue;
        const from = nodes.find((n) => n.id === w.from), to = nodes.find((n) => n.id === w.to);
        if (!NODE_KINDS[from.kind].output || !NODE_KINDS[to.kind].input) continue;
        if (wires.some((x) => x.from === w.from && x.to === w.to)) continue;
        wires.push({ from: w.from, to: w.to });
    }
    return { v: 1, nodes, wires };
}

export function readGraph(content) {
    const line = lines(content).find((l) => l.startsWith(GRAPH));
    if (!line) return { v: 1, nodes: [], wires: [] };
    try { return cleanGraph(JSON.parse(line.slice(GRAPH.length))); } catch { return { v: 1, nodes: [], wires: [] }; }
}

// The graph line sits right under the board-type line; the page-outline sidecar stays the last line.
export function writeGraph(content, graph) {
    const isMain = isMainBoardContent(content);
    const dur = readBoardDuration(content);
    const markers = readBoardMarkers(content);
    const layers = readBoardLayers(content);
    const rest = lines(content).filter(
        (l) => !l.startsWith(GRAPH) && !l.startsWith(DURATION_MARK) && !l.startsWith(MARKERS_MARK) && !l.startsWith(LAYERS_MARK) && l.trim() !== MARK && l.trim() !== MAIN_MARK
    );
    while (rest.length && !rest[0].trim()) rest.shift();
    const head = [];
    if (isMain) head.push(MAIN_MARK);
    if (dur != null) head.push(`${DURATION_MARK}${dur}`);
    if (markers.length) head.push(`${MARKERS_MARK}${JSON.stringify(markers)}`);
    if (layers.length) head.push(`${LAYERS_MARK}${JSON.stringify(layers)}`);
    head.push(MARK, GRAPH + JSON.stringify(cleanGraph(graph)));
    return [...head, ...rest].join('\n').replace(/\n*$/, '\n');
}

// Shot <-> generative keeps everything: only the board-type line changes. Whatever the other type uses stays in the
// text (hidden while the board is the other type) and comes back when the type is switched back.
export function setBoardType(content, type) {
    if (type === 'generative') return isGenerativeContent(content) ? content : writeGraph(content, readGraph(content));
    const out = lines(content).filter((l) => l.trim() !== MARK).join('\n');
    return out.replace(/^\n+/, '');
}

// What a type change would hide (shown before it is applied).
export function typeChangeNotes(content, to, shotCount) {
    if (to === 'generative') {
        return shotCount ? [`${shotCount} shot${shotCount === 1 ? '' : 's'} stay in the board text but are not shown while it is a generative board.`] : [];
    }
    const g = readGraph(content);
    return g.nodes.length ? [`${g.nodes.length} node${g.nodes.length === 1 ? '' : 's'} and ${g.wires.length} wire${g.wires.length === 1 ? '' : 's'} stay in the board text but are not shown while it is a shot board.`] : [];
}

export const outputKey = (boardId, nodeId) => `gen-${boardId}-${nodeId}`;
export const shotSourceFor = (boardId, nodeId) => `${Number(boardId)}:${nodeId}`;
export function readShotSource(source) {
    const m = /^(\d{1,9}):(n\d{1,6})$/.exec(String(source || ''));
    const boardId = m ? Number(m[1]) : 0;
    if (!m || boardId <= 0) return null;
    return { boardId, nodeId: m[2], key: outputKey(boardId, m[2]) };
}

/**
 * Reconcile legacy/foreign storyboard outputs without guessing ownership.
 * Only outputs whose explicit gen-<boardId>-<nodeId> stamp matches this board
 * and an existing node are marked 'owned'; foreign or unstamped outputs stay
 * unowned/foreign so they are never silently reassigned.
 */
export function reconcileLegacyOutputs(outputs = [], { boardId, knownNodeIds = [] } = {}) {
    const known = new Set(Array.isArray(knownNodeIds) ? knownNodeIds : []);
    const targetBoard = Number(boardId);
    const owned = [];
    const foreign = [];
    const unowned = [];
    for (const item of outputs || []) {
        const key = typeof item === 'string' ? item : String(item?.key || item?.outputKey || '');
        const m = /^gen-([1-9]\d*)-(n\d{1,6})$/.exec(key.trim());
        if (!m) {
            unowned.push({ key, status: 'unowned_legacy', reason: 'missing_ownership_stamp', item });
            continue;
        }
        const outBoard = Number(m[1]);
        const nodeId = m[2];
        if (outBoard !== targetBoard) {
            foreign.push({ key, status: 'foreign_board', boardId: outBoard, nodeId, item });
            continue;
        }
        if (!known.has(nodeId)) {
            unowned.push({ key, status: 'unowned_legacy', boardId: outBoard, nodeId, reason: 'unknown_node_id', item });
            continue;
        }
        owned.push({ key, status: 'owned', boardId: outBoard, nodeId, item });
    }
    return { owned, foreign, unowned };
}
// Smooth cubic wire between two port points; bend bows the controls so wires sharing a port stay legible.
export function wireCurve([x1, y1], [x2, y2], bend = 0) {
    const dx = Math.max(40, Math.abs(x2 - x1) / 2);
    const off = Math.max(-24, Math.min(24, Number(bend) || 0));
    return `M${x1},${y1} C${x1 + dx},${y1 + off} ${x2 - dx},${y2 + off} ${x2},${y2}`;
}

// Prompt text a node would send: every wired prompt/LLM node's text (in wire order; an LLM node that has run passes
// its answer, otherwise its instruction), then its own direction.
const passedText = (n) => (n.kind === 'llm' && n.output_text ? n.output_text : n.text);
export function compilePrompt(graph, node) {
    const parts = graph.wires.filter((w) => w.to === node.id).map((w) => graph.nodes.find((n) => n.id === w.from))
        .filter((n) => n && (n.kind === 'prompt' || n.kind === 'llm') && passedText(n)).map((n) => passedText(n).trim());
    if (node.text) parts.push(node.text.trim());
    return parts.join('\n\n');
}

// ---- the board view ------------------------------------------------------------------------------------------
// host: { boardId, content, models: Promise<catalog>, shotUrl(key) -> Promise<url>, save(graph) -> Promise,
//         run(node, { model_id, kind, prompt, refs }) -> Promise<result>, videoUrl(key) -> Promise<url>, shotBoards() -> [{ id, title, shots:[{ key, label, start_s, end_s }] }],
//         shotLabel(board, shot), linkedShots(nodeId) -> [{ boardId, shotKey, label }], linkToShot({...}) -> Promise, unlinkShot({...}) -> Promise,
//         selectedKey, onSelect(id) }
export function createGenerativeBoard(host) {
    let graph = readGraph(host.content);
    let selected = host.selectedKey && graph.nodes.some((n) => n.id === host.selectedKey) ? host.selectedKey : null;
    let selectedWire = null;
    let models = [];
    let confirmFor = null;
    let busy = false;
    const el = document.createElement('div');
    el.className = 'gen-board';
    el.innerHTML = `<div class="gen-body">
            <div class="gen-viewport" tabindex="0" role="application" aria-label="Generative board: drag a node by its title to move it; drag from an output dot to an input dot to wire them; right-click to add a node">
                <div class="gen-stage" style="width:${STAGE_W}px;height:${STAGE_H}px">
                    <svg class="gen-wires" width="${STAGE_W}" height="${STAGE_H}" aria-hidden="true"><defs><marker id="gen-arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="currentColor"/></marker><marker id="gen-arrow-seq" markerWidth="12" markerHeight="12" refX="10" refY="6" orient="auto" markerUnits="userSpaceOnUse"><path d="M1,1 L11,6 L1,11 L3.5,6 z"/></marker><marker id="gen-arrow-selected" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto"><path d="M0,0 L8,4 L0,8 z" fill="var(--studio-accent)"/></marker>${[0, 1, 2, 3, 4, 5].map((i) => `<marker id="gen-arrow-note-${i}" markerWidth="10" markerHeight="10" refX="8" refY="5" orient="auto" markerUnits="userSpaceOnUse"><path d="M1,1 L9,5 L1,9 z" fill="var(--gen-seq-${i})"/></marker>`).join('')}</defs><g data-wires></g><path class="gen-wire-draft" data-draft d="" hidden/></svg>
                    <div class="gen-nodes" role="list" aria-label="Nodes"></div>
                </div>
            </div>
            <div class="erd-dock erd-dock-left gen-add-dock" role="toolbar" aria-label="Add a node">
                <button type="button" class="erd-dock-button erd-dock-wide" data-gen-add-toggle aria-haspopup="menu" aria-expanded="false" aria-label="Add node" title="Add node (or right-click canvas)"><svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true" focusable="false"><path d="M8 3v10M3 8h10" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg><span class="erd-dock-label erd-dock-label-keep">Add node</span></button>
            </div>
            <div class="board-context-menu gen-add-menu hidden" data-gen-add-menu role="menu" aria-label="Add node">
                ${Object.entries(NODE_KINDS).map(([kind, k]) => `<button type="button" role="menuitem" data-gen-add="${kind}">${esc(k.label)}</button>`).join('')}
            </div>
            <aside class="gen-inspector" aria-label="Node details" hidden></aside>
        </div>`;
    const viewport = el.querySelector('.gen-viewport');
    const nodesEl = el.querySelector('.gen-nodes');
    const wiresEl = el.querySelector('[data-wires]');
    const draft = el.querySelector('[data-draft]');
    const inspector = el.querySelector('.gen-inspector');
    const byId = (id) => graph.nodes.find((n) => n.id === id);
    const nodeTitle = (n) => n.title || `${NODE_KINDS[n.kind].label} ${n.id.slice(1)}`;
    const imgCache = new Map();
    const paintImage = async (img, key) => {
        if (!key) return;
        if (!imgCache.has(key)) imgCache.set(key, Promise.resolve(host.shotUrl(key)).catch(() => ''));
        const url = await imgCache.get(key);
        if (url && img.isConnected) img.src = url;
    };

    const videoCache = new Map();
    const paintVideo = async (video, key) => {
        if (!key || !host.videoUrl) return;
        if (!videoCache.has(key)) videoCache.set(key, Promise.resolve(host.videoUrl(key)).catch(() => ''));
        const url = await videoCache.get(key);
        if (url && video.isConnected) video.src = url;
    };
    const audioCache = new Map();
    const paintAudio = async (audioEl, key) => {
        if (!key || !host.audioUrl) return;
        if (!audioCache.has(key)) audioCache.set(key, Promise.resolve(host.audioUrl(key)).catch(() => ''));
        const url = await audioCache.get(key);
        if (url && audioEl.isConnected) audioEl.src = url;
    };
    const kindModels = (kind) => models.filter((m) => (m.kind || 'image') === kind);

    async function persist() {
        try { await host.save(cleanGraph(graph)); }
        catch (error) { host.onError?.(error?.message || 'Could not save the board.'); }
    }

    const takes = (n) => graph.wires.filter((w) => w.to === n.id).map((w) => byId(w.from)).filter((src) => src?.output?.key);
    function nodeBody(n) {
        if (n.kind === 'prompt') return `<p class="gen-node-text">${esc((n.text || 'No text yet').slice(0, 160))}</p>`;
        if (n.kind === 'llm') {
            const llm = models.find((m) => m.id === n.model);
            return `<p class="gen-node-text">${esc((n.output_text || n.text || 'No text yet').slice(0, 160))}</p><small class="gen-node-meta">${esc(llm?.name || n.model || 'No model chosen')}</small>`;
        }
        if (n.kind === 'compare') {
            const list = takes(n);
            return list.length ? `<div class="gen-takes">${list.map((src) => `<figure>${src.kind === 'video'
                ? `<video muted controls preload="metadata" playsinline aria-label="${esc(nodeTitle(src))}" data-gen-video="${esc(src.output.key)}"></video>`
                : `<img alt="${esc(nodeTitle(src))}" data-gen-img="${esc(src.output.key)}">`}<figcaption>${esc(nodeTitle(src))}</figcaption></figure>`).join('')}</div>`
                : '<p class="gen-node-text">Wire image or video outputs in to compare takes side by side.</p>';
        }
        const model = models.find((m) => m.id === n.model);
        const shots = (n.shot_inputs || []).length;
        const linked = host.linkedShots?.(n.id)?.length || 0;
        const out = !n.output?.key ? `<div class="gen-node-empty">${n.kind === 'audio' ? 'No audio yet' : 'No output yet'}</div>`
            : n.kind === 'audio' ? `<audio class="gen-node-audio" controls preload="metadata" aria-label="Output of ${esc(nodeTitle(n))}" data-gen-audio="${esc(n.output.key)}"></audio>`
                : n.kind === 'video' ? `<video class="gen-node-img" muted controls preload="metadata" playsinline aria-label="Output of ${esc(nodeTitle(n))}" data-gen-video="${esc(n.output.key)}"></video>`
                    : `<img class="gen-node-img" alt="Output of ${esc(nodeTitle(n))}" data-gen-img="${esc(n.output.key)}">`;
        return `${out}
            <small class="gen-node-meta">${esc(model?.name || n.model || 'No model chosen')}${n.kind === 'audio' && n.output?.duration_s ? ` · ${n.output.duration_s}s` : ''}${shots ? ` · ${shots} shot input${shots === 1 ? '' : 's'}` : ''}${linked ? ` · linked to ${linked} shot${linked === 1 ? '' : 's'}` : ''}</small>`;
    }
    // Sequence layout (display only, nothing is saved): video shots in one left-to-right row, and under each shot its
    // prompt and reference cards stacked as notes. Only used when every wire runs from a note into a shot.
    const SHOT_GAP = 130, NOTE_GAP = 8, TOP = 12, LEFT = 96, UNDER = 36;
    let seq = null;
    function sequenceLayout() {
        // A shot is a video node that is not wired forward into another video. A video wired into a shot is one of its versions.
        const videos = graph.nodes.filter((n) => n.kind === 'video');
        const videoIds = new Set(videos.map((n) => n.id));
        const versionIds = new Set(graph.wires.filter((w) => videoIds.has(w.from) && videoIds.has(w.to)).map((w) => w.from));
        const shots = videos.filter((n) => !versionIds.has(n.id));
        const ids = new Set(shots.map((n) => n.id));
        if (shots.length < 2 || !graph.wires.length || !graph.wires.every((w) => ids.has(w.to) && !ids.has(w.from))) return null;
        const height = (id) => nodesEl.querySelector('[data-node="' + id + '"]')?.offsetHeight || NODE_H;
        const pos = new Map(), colour = new Map(), notesOf = new Map();
        shots.forEach((shot, i) => {
            const x = LEFT + i * (NODE_W + SHOT_GAP);
            pos.set(shot.id, [x, TOP]);
            colour.set(shot.id, i % 6);
            const versionNo = (n) => { const m = String(n.title || '').match(/\bv(\d+)\b/i); return m ? Number(m[1]) : 9999; };
            const notes = graph.wires.filter((w) => w.to === shot.id).map((w) => byId(w.from)).filter(Boolean)
                .sort((a, b) => (a.kind === 'prompt' ? 0 : a.kind === 'video' ? 2 : 1) - (b.kind === 'prompt' ? 0 : b.kind === 'video' ? 2 : 1)
                    || (a.kind === 'video' && b.kind === 'video' ? versionNo(a) - versionNo(b) : 0));
            notesOf.set(shot.id, notes);
            let y = TOP + height(shot.id) + UNDER;
            for (const note of notes) {
                pos.set(note.id, [x, y]);
                colour.set(note.id, i % 6);
                y += height(note.id) + NOTE_GAP;
            }
        });
        return { shots, pos, colour, notesOf };
    }
    const posOf = (n) => seq?.pos.get(n.id) || [n.x, n.y];
    function renderNodes() {
        seq = sequenceLayout();
        nodesEl.innerHTML = graph.nodes.map((n) => {
            const k = NODE_KINDS[n.kind];
            return `<div class="gen-node${n.id === selected ? ' selected' : ''}" role="listitem" tabindex="0" data-node="${n.id}" data-kind="${n.kind}"${host.linkedShots?.(n.id)?.length ? ' data-linked="1"' : ''}${seq?.colour.has(n.id) ? ` data-seq="${seq.colour.get(n.id)}"` : ''} style="transform:translate(${posOf(n)[0]}px,${posOf(n)[1]}px);width:${NODE_W}px;min-height:${NODE_H}px" aria-label="${esc(`${k.label} node: ${nodeTitle(n)}`)}">
                <header class="gen-node-head" data-drag><span class="gen-node-kind">${esc(k.label)}</span><strong>${esc(nodeTitle(n))}</strong></header>
                <div class="gen-node-body">${nodeBody(n)}</div>
                ${k.input ? `<button type="button" class="gen-port gen-port-in" data-port="in" aria-label="Input of ${esc(nodeTitle(n))}" title="Input"></button>` : ''}
                ${k.output ? `<button type="button" class="gen-port gen-port-out" data-port="out" aria-label="Output of ${esc(nodeTitle(n))}: drag to an input" title="Output: drag to an input"></button>` : ''}
            </div>`;
        }).join('');
        nodesEl.querySelectorAll('[data-gen-img]').forEach((img) => paintImage(img, img.dataset.genImg));
        nodesEl.querySelectorAll('[data-gen-video]').forEach((video) => paintVideo(video, video.dataset.genVideo));
        nodesEl.querySelectorAll('[data-gen-audio]').forEach((audioEl) => paintAudio(audioEl, audioEl.dataset.genAudio));
        if (seq) {
            seq = sequenceLayout();
            nodesEl.querySelectorAll('.gen-node').forEach((card) => { const [x, y] = seq.pos.get(card.dataset.node) || [0, 0]; card.style.transform = `translate(${x}px,${y}px)`; });
        }
        renderWires();
    }
    const portPos = (n, side) => [posOf(n)[0] + (side === 'out' ? NODE_W : 0), posOf(n)[1] + 22];
    const curve = wireCurve;
    // A wire whose straight run would pass behind another node drops into the gap under that row and runs along it,
    // rising back to the input in the gap before the target, so every connection stays visible and clear of the nodes.
    // Wires that share a gap are spread across it by length, longest lowest.
    function wirePath(a, b, i) {
        const p1 = portPos(a, 'out'), p2 = portPos(b, 'in');
        const left = Math.min(p1[0], p2[0]), right = Math.max(p1[0], p2[0]);
        const box = (n) => ({ top: n.y, bottom: n.y + (nodesEl.querySelector('[data-node="' + n.id + '"]')?.offsetHeight || NODE_H) });
        const between = graph.nodes.filter((n) => n.id !== a.id && n.id !== b.id && n.x < right && n.x + NODE_W > left);
        const over = between.filter((n) => box(n).top < Math.max(p1[1], p2[1]) + 8 && box(n).bottom > Math.min(p1[1], p2[1]) - 8);
        if (!over.length) {
            const peers = graph.wires.filter((w) => w.from === a.id && byId(w.to));
            const slot = peers.findIndex((w) => w.to === b.id);
            const bend = peers.length > 1 ? (Math.max(0, slot) - (peers.length - 1) / 2) * 10 : 0;
            return curve(p1, p2, bend);
        }
        const row = [a, b, ...between].filter((n) => box(n).top < Math.max(a.y, b.y) + NODE_H && box(n).bottom > Math.min(a.y, b.y));
        const floor = Math.max(...row.map((n) => box(n).bottom));
        const next = Math.min(floor + 48, ...graph.nodes.filter((n) => n.y >= floor - 1 && n.x < right && n.x + NODE_W > left).map((n) => n.y));
        const span = (w) => Math.abs(byId(w.to).x - byId(w.from).x);
        const group = graph.wires.filter((w, j) => j !== i && byId(w.from) && byId(w.to) && Math.abs(byId(w.from).y - a.y) < NODE_H && Math.abs(byId(w.to).y - b.y) < NODE_H);
        const longer = group.filter((w) => span(w) > right - left).length;
        const yb = floor + (next - floor) * (longer + 1) / (group.length + 1);
        const s = p2[0] >= p1[0] ? 1 : -1, r = 16, k = Math.min(90, (yb - Math.min(p1[1], p2[1])) * 0.55);
        const ax = p1[0] + 2 * r * s, bx = p2[0] - 2 * r * s;
        return 'M' + p1[0] + ',' + p1[1] + ' C' + (p1[0] + r * s) + ',' + p1[1] + ' ' + (p1[0] + r * s) + ',' + (p1[1] + k) + ' ' + ax + ',' + yb
            + ' C' + (ax + 40 * s) + ',' + yb + ' ' + (bx - 40 * s) + ',' + yb + ' ' + bx + ',' + yb
            + ' C' + (p2[0] - r * s) + ',' + (p2[1] + k) + ' ' + (p2[0] - r * s) + ',' + p2[1] + ' ' + p2[0] + ',' + p2[1];
    }
    const heightOf = (n) => nodesEl.querySelector('[data-node="' + n.id + '"]')?.offsetHeight || NODE_H;
    // Note -> shot: a smooth curve from the top-left of the note, out to the left of the column, and up into the bottom of the shot.
    function notePath(note, shot, k) {
        const [nx, ny] = posOf(note), [sx, sy] = posOf(shot);
        const x1 = nx, y1 = ny + 22;
        const y2 = sy + heightOf(shot);
        const notes = seq.notesOf.get(shot.id) || [];
        const count = Math.max(1, notes.length);
        const x2 = sx + NODE_W * (k + 1) / (count + 1);
        // One lane per shot, just left of the column, so the notes read as one bundle into the shot.
        const lane = Math.max(10, nx - 28);
        const firstTop = notes.length ? posOf(notes[0])[1] : y2 + UNDER;
        const gap = y2 + Math.max(10, (firstTop - y2) * 0.5);
        const rise = Math.min(y1, gap);
        return `M${x1},${y1} C${lane},${y1} ${lane},${(y1 + rise) / 2} ${lane},${rise}`
            + ` C${lane},${y2 + 4} ${x2},${y2 + 26} ${x2},${y2}`;
    }
    function renderWires() {
        if (seq) {
            const notes = graph.wires.map((w, i) => {
                const a = byId(w.from), b = byId(w.to);
                if (!a || !b) return '';
                const list = seq.notesOf.get(b.id) || [];
                const d = notePath(a, b, Math.max(0, list.indexOf(a)));
                return `<g class="gen-wire gen-wire-note${selectedWire === i ? ' selected' : ''}" data-wire="${i}" data-seq="${seq.colour.get(b.id)}" tabindex="0" role="button" aria-label="Wire from ${esc(nodeTitle(a))} to ${esc(nodeTitle(b))}"><title>${esc(nodeTitle(a))} → ${esc(nodeTitle(b))}</title><path class="gen-wire-hit" d="${d}"/><path class="gen-wire-line" d="${d}" marker-end="url(#gen-arrow-note-${seq.colour.get(b.id)})"/></g>`;
            }).join('');
            const chain = seq.shots.slice(1).map((shot, i) => {
                const prev = seq.shots[i];
                const [px, py] = posOf(prev), [x, y] = posOf(shot);
                const y1 = py + 36, y2 = y + 36;
                const d = `M${px + NODE_W + 10},${y1} C${px + NODE_W + 50},${y1} ${x - 50},${y2} ${x - 12},${y2}`;
                return `<g class="gen-wire gen-wire-seq" data-seq="${seq.colour.get(shot.id)}"><title>${esc(nodeTitle(prev))} → ${esc(nodeTitle(shot))}</title><path class="gen-wire-line" d="${d}" marker-end="url(#gen-arrow-seq)"/></g>`;
            }).join('');
            wiresEl.innerHTML = notes + chain;
            return;
        }
        wiresEl.innerHTML = graph.wires.map((w, i) => {
            const a = byId(w.from), b = byId(w.to);
            if (!a || !b) return '';
            const d = wirePath(a, b, i);
            return `<g class="gen-wire${selectedWire === i ? ' selected' : ''}" data-wire="${i}" tabindex="0" role="button" aria-label="Wire from ${esc(nodeTitle(a))} to ${esc(nodeTitle(b))}"><title>${esc(nodeTitle(a))} → ${esc(nodeTitle(b))}</title><path class="gen-wire-hit" d="${d}"/><path class="gen-wire-line" d="${d}" marker-end="url(#${selectedWire === i ? 'gen-arrow-selected' : 'gen-arrow'})"/></g>`;
        }).join('');
    }

    function select(id, { focus = false } = {}) {
        selected = id; selectedWire = null; confirmFor = null;
        host.onSelect?.(id, byId(id));
        nodesEl.querySelectorAll('.gen-node').forEach((c) => c.classList.toggle('selected', c.dataset.node === id));
        renderWires();
        renderInspector();
        if (focus) nodesEl.querySelector(`[data-node="${id}"]`)?.focus({ preventScroll: true });
    }

    function addNode(kind, at = null) {
        let max = 0;
        for (const n of graph.nodes) max = Math.max(max, Number(n.id.slice(1)) || 0);
        const id = `n${max + 1}`;
        let x, y;
        if (at && Number.isFinite(at.x) && Number.isFinite(at.y)) {
            x = Math.max(0, Math.min(STAGE_W - NODE_W, Math.round(at.x)));
            y = Math.max(0, Math.min(STAGE_H - NODE_H, Math.round(at.y)));
        } else {
            // First free spot in the visible area (left to right, then down), so new nodes never land on top of others.
            const taken = (cx, cy) => graph.nodes.some((n) => cx < n.x + NODE_W + 30 && n.x < cx + NODE_W + 30 && cy < n.y + 250 && n.y < cy + 250);
            const left = viewport.scrollLeft + 30, top = viewport.scrollTop + 30;
            const cols = Math.max(1, Math.floor((viewport.clientWidth - 60) / (NODE_W + 40)));
            x = left; y = top;
            for (let i = 0; i < 400; i += 1) {
                x = left + (i % cols) * (NODE_W + 40);
                y = top + Math.floor(i / cols) * 270;
                if (!taken(x, y)) break;
            }
        }
        graph = cleanGraph({ ...graph, nodes: [...graph.nodes, { id, kind, x, y }] });
        renderNodes();
        select(id, { focus: true });
        persist();
    }

    function renderInspector() {
        const n = selected ? byId(selected) : null;
        if (selectedWire != null && graph.wires[selectedWire]) {
            const w = graph.wires[selectedWire];
            inspector.hidden = false;
            inspector.innerHTML = `<h4>Wire</h4><p>${esc(nodeTitle(byId(w.from)))} → ${esc(nodeTitle(byId(w.to)))}</p><button type="button" class="header-button" data-gen-remove-wire>Remove wire</button>`;
            inspector.querySelector('[data-gen-remove-wire]').onclick = () => { graph.wires.splice(selectedWire, 1); selectedWire = null; renderNodes(); renderInspector(); persist(); };
            return;
        }
        if (!n) { inspector.hidden = true; inspector.innerHTML = ''; return; }
        inspector.hidden = false;
        const k = NODE_KINDS[n.kind];
        const runnable = n.kind === 'image' || n.kind === 'video' || n.kind === 'audio' || n.kind === 'llm';
        const choices = runnable ? kindModels(n.kind) : [];
        const listed = choices.some((m) => m.id === n.model);
        const modelOptions = `${n.model ? '' : '<option value="" selected>Choose a model…</option>'}${choices.map((m) => `<option value="${esc(m.id)}"${m.id === n.model ? ' selected' : ''}${m.available === false && m.id !== n.model ? ' disabled' : ''}>${esc(m.name)}${m.available === false ? ' (not configured)' : ''}</option>`).join('')}${n.model && !listed ? `<option value="${esc(n.model)}" selected>${esc(n.model)} (unlisted)</option>` : ''}`;
        const shotInputs = (n.shot_inputs || []).map((s) => `<li>${esc(host.shotLabel?.(s.board, s.shot) || s.shot)}</li>`).join('');
        const linked = (n.kind === 'image' || n.kind === 'video') ? (host.linkedShots?.(n.id) || []) : [];
        const audioLinks = n.kind === 'audio' ? (host.linkedAudioLayers?.(n.id) || []) : [];
        inspector.innerHTML = `<h4>${esc(k.label)} node</h4>
            <label>Title<input type="text" maxlength="80" data-gen-field="title" value="${esc(n.title || '')}" placeholder="${esc(nodeTitle(n))}"></label>
            ${n.kind === 'compare' ? '' : `<label>${n.kind === 'prompt' ? 'Prompt' : n.kind === 'llm' ? 'Instruction' : n.kind === 'audio' ? 'Script / prompt' : 'Direction'}<textarea rows="5" maxlength="4000" data-gen-field="text">${esc(n.text || '')}</textarea></label>`}
            ${runnable && (choices.length || n.model) ? `<label>Model<select data-gen-field="model">${modelOptions}</select></label>` : ''}
            ${runnable && !choices.length && !n.model ? `<p class="gen-note">No ${n.kind === 'llm' ? 'LLM' : n.kind} models in the catalog.</p>` : ''}
            ${shotInputs ? `<div class="gen-shot-inputs"><strong>Shot images in</strong><ul>${shotInputs}</ul></div>` : ''}
            ${runnable ? `<div class="gen-run">
                <button type="button" class="header-button" data-gen-run>Run</button>
                <div class="gen-confirm" data-gen-confirm hidden><span data-gen-confirm-text></span><button type="button" class="header-button primary" data-gen-go>Confirm run</button><button type="button" class="header-button" data-gen-cancel>Cancel</button></div>
                <p class="gen-status" role="status" data-gen-status hidden></p>
                <p class="gen-error" role="alert" data-gen-error hidden></p>
            </div>` : ''}
            ${(n.kind === 'image' || n.kind === 'video') && n.output?.key ? linkFormHtml(n, linked) : ''}
            ${n.kind === 'audio' && n.output?.key ? audioTimelineFormHtml(n, audioLinks) : ''}
            <button type="button" class="header-button gen-delete" data-gen-delete>Delete node</button>`;
        inspector.querySelectorAll('[data-gen-field]').forEach((field) => field.addEventListener('change', () => {
            const node = byId(n.id);
            if (!node) return;
            node[field.dataset.genField] = field.value;
            graph = cleanGraph(graph);
            renderNodes();
            persist();
        }));
        inspector.querySelector('[data-gen-delete]').onclick = () => {
            graph = cleanGraph({ ...graph, nodes: graph.nodes.filter((x) => x.id !== n.id), wires: graph.wires.filter((w) => w.from !== n.id && w.to !== n.id) });
            selected = null; host.onSelect?.(null);
            renderNodes(); renderInspector(); persist();
        };
        if (runnable) wireRun(n);
        if ((n.kind === 'image' || n.kind === 'video') && n.output?.key) wireLinkForm(n);
        if (n.kind === 'audio' && n.output?.key) wireAudioTimelineForm(n);
    }

    // ---- Run (image, video and LLM nodes): catalog cost first, then Confirm; never automatic --------------------
    // Image inputs a run sends: wired image/video outputs (only image files are used server-side), then linked shots.
    const runRefs = (n, model) => {
        const wired = graph.wires.filter((w) => w.to === n.id).map((w) => byId(w.from))
            .filter((src) => src?.output?.key && src.kind !== 'video').map((src) => src.output.key);
        const shots = (n.shot_inputs || []).map((s) => host.shotFrames ? host.shotFrames(s.board, s.shot) : [s.shot]).filter((frames) => frames.length);
        if (n.kind === 'video' && model.max_images > 1 && !wired.length && shots.length === 1) return shots[0];
        return [...wired, ...shots.map(([start]) => start)];
    };
    function wireRun(n) {
        const $ = (s) => inspector.querySelector(s);
        const status = (t) => { $('[data-gen-status]').textContent = t || ''; $('[data-gen-status]').hidden = !t; };
        const error = (t) => { $('[data-gen-error]').textContent = t || ''; $('[data-gen-error]').hidden = !t; };
        const runBtn = $('[data-gen-run]');
        runBtn.disabled = busy;
        runBtn.onclick = () => {
            error(''); status('');
            const model = models.find((m) => m.id === n.model);
            const prompt = compilePrompt(graph, n);
            if (!n.model) return error('Choose a model first.');
            if (!model) return error('That model is not in the catalog. Pick a listed model.');
            if (model.available === false) return error(`${model.name} is not configured on this server.`);
            if (!prompt) return error('Add direction text, or wire a prompt node in.');
            if ((model.min_images || 0) > runRefs(n, model).length) return error(`${model.name} needs a wired image input with an output.`);
            confirmFor = n.id;
            $('[data-gen-confirm-text]').textContent = `Run ${nodeTitle(n)} with ${model.name}? Estimated cost: ${costText(model)}.`;
            $('[data-gen-confirm]').hidden = false;
            $('[data-gen-go]').focus();
        };
        $('[data-gen-cancel]').onclick = () => { confirmFor = null; $('[data-gen-confirm]').hidden = true; runBtn.focus(); };
        $('[data-gen-go]').onclick = async () => {
            if (busy || confirmFor !== n.id) return;
            const model = models.find((m) => m.id === n.model);
            const refs = runRefs(n, model);
            $('[data-gen-confirm]').hidden = true;
            busy = true; runBtn.disabled = true;
            status(`Running with ${model.name}… this can take ${n.kind === 'video' ? 'a few minutes' : 'a minute'}.`);
            try {
                const res = await host.run(n, { model_id: model.id, kind: n.kind, prompt: compilePrompt(graph, n), refs });
                const node = byId(n.id);
                if (node && n.kind === 'llm') { if (typeof res?.text === 'string') node.output_text = res.text; }
                else if (node && res?.screen_key) {
                    node.output = {
                        key: res.screen_key,
                        at: res.captured_at || '',
                        ...(Number.isFinite(Number(res.duration_s)) && Number(res.duration_s) > 0 ? { duration_s: Number(res.duration_s) } : {}),
                    };
                    imgCache.delete(res.screen_key); videoCache.delete(res.screen_key); audioCache.delete(res.screen_key);
                }
                busy = false;
                renderNodes();
                select(n.id);
                persist();
            } catch (e) {
                busy = false; runBtn.disabled = false; status('');
                error(e?.message || 'The run failed.');
            }
        };
    }

    // ---- Link to shot: put this node's output into a shot on a shot board, with its start and end time ---------
    function linkFormHtml(n, linked) {
        const boards = host.shotBoards?.() || [];
        return `<div class="gen-link">
            <strong>Link to shot</strong>
            ${linked.length ? `<ul class="gen-linked">${linked.map((l) => `<li><span>${esc(l.label)}</span><button type="button" class="header-button" data-gen-unlink="${esc(`${l.boardId}|${l.shotKey}`)}">Unlink</button></li>`).join('')}</ul>` : ''}
            ${boards.length ? `<label>Board<select data-link-board>${boards.map((b) => `<option value="${b.id}">${esc(b.title)}</option>`).join('')}</select></label>
            <label>Shot<select data-link-shot></select></label>
            <div class="gen-link-times"><label>Start<select data-link-start></select></label><label>End<select data-link-end></select></label></div>
            <button type="button" class="header-button" data-link-save>Link</button>
            <p class="gen-error" role="alert" data-link-error hidden></p>` : '<p class="gen-note">This plan has no shot boards yet.</p>'}
        </div>`;
    }
    function wireLinkForm(n) {
        const $ = (s) => inspector.querySelector(s);
        inspector.querySelectorAll('[data-gen-unlink]').forEach((b) => b.onclick = async () => {
            const [boardId, shotKey] = b.dataset.genUnlink.split('|');
            b.disabled = true;
            try { await host.unlinkShot({ boardId: Number(boardId), shotKey }); renderNodes(); renderInspector(); }
            catch (e) { b.disabled = false; host.onError?.(e?.message || 'Could not unlink.'); }
        });
        const boardSel = $('[data-link-board]');
        if (!boardSel) return;
        const boards = host.shotBoards();
        const shotSel = $('[data-link-shot]'), startSel = $('[data-link-start]'), endSel = $('[data-link-end]'), err = $('[data-link-error]');
        const showErr = (t) => { err.textContent = t || ''; err.hidden = !t; };
        const fillTimes = () => {
            const board = boards.find((b) => String(b.id) === boardSel.value);
            const shot = board?.shots.find((s) => s.key === shotSel.value);
            const max = rangeMax([...(board?.shots || []).map((s) => s.end_s)]);
            const opt = (cur) => timeOptions(max, cur).map((o) => `<option value="${o.value}"${Math.abs(o.value - cur) < 1e-9 ? ' selected' : ''}>${esc(o.label)}</option>`).join('');
            startSel.innerHTML = opt(shot?.start_s ?? 0);
            endSel.innerHTML = opt(shot?.end_s ?? 5);
            syncEnd();
        };
        const syncEnd = () => {
            const start = Number(startSel.value);
            for (const o of endSel.options) o.disabled = Number(o.value) < start - 1e-9;
            const bad = Number(endSel.value) <= start;
            showErr(bad ? 'End time must be after the start time.' : '');
            return !bad;
        };
        const fillShots = () => {
            const board = boards.find((b) => String(b.id) === boardSel.value);
            shotSel.innerHTML = (board?.shots || []).map((s) => `<option value="${esc(s.key)}">${esc(s.label)}</option>`).join('') || '<option value="">No shots on this board</option>';
            shotSel.disabled = !board?.shots.length;
            fillTimes();
        };
        boardSel.onchange = fillShots;
        shotSel.onchange = fillTimes;
        startSel.onchange = syncEnd;
        endSel.onchange = syncEnd;
        fillShots();
        $('[data-link-save]').onclick = async () => {
            if (!shotSel.value) return showErr('Pick a shot.');
            if (!syncEnd()) return;
            const btn = $('[data-link-save]');
            btn.disabled = true;
            try {
                await host.linkToShot({ boardId: Number(boardSel.value), shotKey: shotSel.value, start_s: Number(startSel.value), end_s: Number(endSel.value), nodeId: n.id });
                renderNodes(); renderInspector();
            } catch (e) { btn.disabled = false; showErr(e?.message || 'Could not link the shot.'); }
        };
    }

    // ---- Send to timeline: place an audio node's output as a synced audio layer on a shot board ---------------
    function audioTimelineFormHtml(n, linked) {
        const boards = host.shotBoards?.() || [];
        return `<div class="gen-link">
            <strong>Send to timeline</strong>
            ${linked.length ? `<ul class="gen-linked">${linked.map((l) => `<li><span>${esc(l.label)}</span><button type="button" class="header-button" data-gen-audio-remove="${esc(`${l.boardId}|${l.layerId}`)}">Remove</button></li>`).join('')}</ul>` : ''}
            ${boards.length ? `<label>Board<select data-audio-board>${boards.map((b) => `<option value="${b.id}">${esc(b.title)}</option>`).join('')}</select></label>
            <label>Start time<select data-audio-start></select></label>
            <button type="button" class="header-button" data-audio-send>Send to timeline</button>
            <p class="gen-error" role="alert" data-audio-error hidden></p>` : '<p class="gen-note">This plan has no shot boards yet.</p>'}
        </div>`;
    }
    function wireAudioTimelineForm(n) {
        const $ = (s) => inspector.querySelector(s);
        inspector.querySelectorAll('[data-gen-audio-remove]').forEach((b) => b.onclick = async () => {
            const [boardId, layerId] = b.dataset.genAudioRemove.split('|');
            b.disabled = true;
            try { await host.removeAudioFromTimeline?.({ boardId: Number(boardId), layerId }); renderInspector(); }
            catch (e) { b.disabled = false; host.onError?.(e?.message || 'Could not remove audio layer.'); }
        });
        const boardSel = $('[data-audio-board]');
        if (!boardSel) return;
        const boards = host.shotBoards();
        const startSel = $('[data-audio-start]');
        const err = $('[data-audio-error]');
        const showErr = (t) => { err.textContent = t || ''; err.hidden = !t; };
        const fillStarts = () => {
            const board = boards.find((b) => String(b.id) === boardSel.value);
            const max = rangeMax([...(board?.shots || []).map((s) => s.end_s)]);
            startSel.innerHTML = timeOptions(max, 0).map((o) => `<option value="${o.value}"${Math.abs(o.value) < 1e-9 ? ' selected' : ''}>${esc(o.label)}</option>`).join('');
        };
        boardSel.onchange = fillStarts;
        fillStarts();
        $('[data-audio-send]').onclick = async () => {
            showErr('');
            const btn = $('[data-audio-send]');
            btn.disabled = true;
            try {
                await host.sendAudioToTimeline?.({
                    boardId: Number(boardSel.value),
                    nodeId: n.id,
                    screenKey: n.output.key,
                    name: nodeTitle(n),
                    start_s: Number(startSel.value) || 0,
                    duration_s: Number(n.output.duration_s) || 0,
                });
                renderInspector();
            } catch (e) {
                btn.disabled = false;
                showErr(e?.message || 'Could not send audio to timeline.');
            }
        };
    }

    // ---- pointer: move nodes, draw wires, select ----------------------------------------------------------------
    let gesture = null;
    const stagePoint = (e) => { const r = el.querySelector('.gen-stage').getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
    viewport.addEventListener('pointerdown', (e) => {
        if (e.button !== 0) return;
        const card = e.target.closest('.gen-node');
        const port = e.target.closest('[data-port="out"]');
        if (card && port) {
            e.preventDefault();
            gesture = { type: 'wire', from: card.dataset.node };
            viewport.setPointerCapture?.(e.pointerId);
            return;
        }
        if (card && e.target.closest('[data-drag]')) {
            const n = byId(card.dataset.node);
            const [px, py] = stagePoint(e);
            const [nx, ny] = posOf(n);
            gesture = { type: 'move', id: n.id, dx: px - nx, dy: py - ny, moved: false };
            viewport.setPointerCapture?.(e.pointerId);
            card.classList.add('dragging');
            return;
        }
        const wire = e.target.closest('[data-wire]');
        if (wire) { selectedWire = Number(wire.dataset.wire); selected = null; host.onSelect?.(null); nodesEl.querySelectorAll('.gen-node.selected').forEach((c) => c.classList.remove('selected')); renderWires(); renderInspector(); wiresEl.querySelector(`[data-wire="${selectedWire}"]`)?.focus({ preventScroll: true }); return; }
        if (card) { select(card.dataset.node); return; }
        if (e.target.closest('.gen-stage')) { selected = null; selectedWire = null; host.onSelect?.(null); nodesEl.querySelectorAll('.gen-node.selected').forEach((c) => c.classList.remove('selected')); renderWires(); renderInspector(); }
    });
    viewport.addEventListener('pointermove', (e) => {
        if (!gesture) return;
        const [px, py] = stagePoint(e);
        if (gesture.type === 'move') {
            const n = byId(gesture.id);
            const x = Math.max(0, Math.min(STAGE_W - NODE_W, Math.round(px - gesture.dx)));
            const y = Math.max(0, Math.min(STAGE_H - NODE_H, Math.round(py - gesture.dy)));
            // Sequence positions are display only: a drag moves the card on screen and never rewrites the saved x, y.
            if (seq?.pos.has(n.id)) { seq.pos.set(n.id, [x, y]); gesture.displayOnly = true; }
            else { n.x = x; n.y = y; }
            gesture.moved = true;
            const card = nodesEl.querySelector(`[data-node="${n.id}"]`);
            if (card) card.style.transform = `translate(${x}px,${y}px)`;
            renderWires();
        } else {
            const a = byId(gesture.from);
            draft.setAttribute('d', curve(portPos(a, 'out'), [px, py]));
            draft.hidden = false;
        }
    });
    const endGesture = (e, cancelled) => {
        if (!gesture) return;
        const g = gesture;
        gesture = null;
        draft.hidden = true;
        if (g.type === 'move') {
            nodesEl.querySelector(`[data-node="${g.id}"]`)?.classList.remove('dragging');
            if (g.moved && !cancelled && !g.displayOnly) persist();
            else if (!g.moved) select(g.id);
            return;
        }
        if (cancelled) return;
        const target = document.elementFromPoint(e.clientX, e.clientY)?.closest('.gen-node');
        const to = target ? byId(target.dataset.node) : null;
        if (to && to.id !== g.from && NODE_KINDS[to.kind].input && !graph.wires.some((w) => w.from === g.from && w.to === to.id)) {
            graph = cleanGraph({ ...graph, wires: [...graph.wires, { from: g.from, to: to.id }] });
            renderNodes();
            persist();
        }
    };
    viewport.addEventListener('pointerup', (e) => endGesture(e, false));
    viewport.addEventListener('pointercancel', (e) => endGesture(e, true));
    viewport.addEventListener('keydown', (e) => {
        if (e.target.closest('input, textarea, select')) return;
        const wire = e.target.closest?.('[data-wire]');
        if (wire && (e.key === 'Enter' || e.key === ' ')) {
            e.preventDefault(); selectedWire = Number(wire.dataset.wire); selected = null; host.onSelect?.(null);
            nodesEl.querySelectorAll('.gen-node.selected').forEach((c) => c.classList.remove('selected')); renderWires(); renderInspector();
            wiresEl.querySelector(`[data-wire="${selectedWire}"]`)?.focus({ preventScroll: true }); return;
        }
        if ((e.key === 'Delete' || e.key === 'Backspace') && selectedWire != null) { e.preventDefault(); graph.wires.splice(selectedWire, 1); selectedWire = null; renderNodes(); renderInspector(); persist(); }
        const card = e.target.closest?.('.gen-node');
        if (card && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); select(card.dataset.node); }
    });
    const addToggle = el.querySelector('[data-gen-add-toggle]');
    const addMenu = el.querySelector('[data-gen-add-menu]');
    const genAc = new AbortController();
    let pendingAddPoint = null;
    const closeAddMenu = () => {
        if (!addMenu || addMenu.classList.contains('hidden')) return;
        addMenu.classList.add('hidden');
        addToggle?.setAttribute('aria-expanded', 'false');
        pendingAddPoint = null;
    };
    const openAddMenu = (clientX, clientY, stageCoords = null) => {
        if (!addMenu) return;
        pendingAddPoint = stageCoords;
        addMenu.classList.remove('hidden');
        addMenu.style.position = 'fixed';
        addMenu.style.left = '0px';
        addMenu.style.top = '0px';
        const rect = addMenu.getBoundingClientRect();
        const left = Math.max(8, Math.min(clientX, window.innerWidth - rect.width - 8));
        const top = Math.max(8, Math.min(clientY, window.innerHeight - rect.height - 8));
        addMenu.style.left = `${Math.round(left)}px`;
        addMenu.style.top = `${Math.round(top)}px`;
        addMenu.querySelector('[data-gen-add]')?.focus({ preventScroll: true });
    };
    addToggle?.addEventListener('click', (e) => {
        e.stopPropagation();
        if (!addMenu.classList.contains('hidden')) { closeAddMenu(); return; }
        const r = addToggle.getBoundingClientRect();
        addToggle.setAttribute('aria-expanded', 'true');
        openAddMenu(r.left, Math.max(8, r.top - 190));
    });
    viewport.addEventListener('contextmenu', (e) => {
        if (e.target.closest('.gen-node')) return;
        e.preventDefault();
        e.stopPropagation();
        const [px, py] = stagePoint(e);
        openAddMenu(e.clientX, e.clientY, { x: px, y: py });
    });
    addMenu?.addEventListener('keydown', (e) => {
        const items = [...addMenu.querySelectorAll('[data-gen-add]')];
        if (!items.length) return;
        const idx = items.indexOf(document.activeElement);
        if (e.key === 'Escape') { e.preventDefault(); closeAddMenu(); addToggle?.focus({ preventScroll: true }); }
        else if (e.key === 'ArrowDown') { e.preventDefault(); items[(idx + 1) % items.length].focus(); }
        else if (e.key === 'ArrowUp') { e.preventDefault(); items[(idx - 1 + items.length) % items.length].focus(); }
    });
    document.addEventListener('pointerdown', (e) => {
        if (!addMenu?.contains(e.target) && !addToggle?.contains(e.target)) closeAddMenu();
    }, { signal: genAc.signal });
    el.querySelectorAll('[data-gen-add]').forEach((b) => b.addEventListener('click', () => {
        const pt = pendingAddPoint;
        closeAddMenu();
        addNode(b.dataset.genAdd, pt);
    }));

    renderNodes();
    renderInspector();
    Promise.resolve(host.models).then((list) => { models = Array.isArray(list) ? list : []; renderNodes(); if (!busy) renderInspector(); }).catch(() => {});
    return {
        el,
        get graph() { return cleanGraph(graph); },
        mounted() {
            const first = graph.nodes.find((n) => n.id === selected) || graph.nodes[0];
            if (first) { viewport.scrollLeft = Math.max(0, first.x - 40); viewport.scrollTop = Math.max(0, first.y - 40); }
        },
        destroy() { genAc.abort(); el.remove(); },
    };
}
