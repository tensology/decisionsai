// Video production Kanban: the board a video / storyboard plan gets instead of the website ticket Kanban.
// Cards are storyboard shots (read from the plan's shot boards); only each card's stage is stored, in the settings
// database (/production-stages). A card's action is its generative board link (the shot's "source" =
// "<board id>:<node id>"): dropping it on Generate prices that node, asks for a Confirm, then runs it through the same
// host routes the generative board uses (/generative-run for video, /regenerate-frame for image). When the node has a
// new take the card moves to Review. Website / sitemap plans keep the existing ticket Kanban; nothing here touches it.
import { parseWireframe } from '../planning/wireframe.js?v=20261207-stencil-v3';
import { readSidecar } from '../planning/flow-meta.js?v=20261207-shot-cards3';
import { isGenerativeContent, readGraph, writeGraph, compilePrompt, NODE_KINDS, outputKey } from '../planning/generative-board.js?v=20261207-shot-cards3';
import { costText } from '../planning/shot-modal.js?v=20261207-shot-cards3';

export const PRODUCTION_STAGES = [
    { id: 'concept', label: 'Concept' },
    { id: 'script', label: 'Script' },
    { id: 'storyboard', label: 'Storyboard' },
    { id: 'generate', label: 'Generate' },
    { id: 'review', label: 'Review' },
    { id: 'approved', label: 'Approved' },
];
const STAGE_IDS = new Set(PRODUCTION_STAGES.map((s) => s.id));
const BOARD_TYPES = ['wireframe', 'flows', 'reviewed_stencil'];
const isShot = (sc) => sc?.attrs?.id && (/^\/shot\//i.test(sc.attrs.route || '') || /^shot_/i.test(sc.attrs.id));

// ---- plan type ----------------------------------------------------------------------------------------------------
// Same rule as the Plan view (isStoryboardWorkspace in planning/conversation.js): plan-setup.json plan_type "video",
// or a page-outline board that holds storyboard shots (route="/shot/..." or id=shot_...). Anything else is a website plan.
export function planBoardType(setup, items) {
    if (setup?.plan_type === 'video') return 'production';
    const storyboard = (items || []).some((it) => it.item_type === 'wireframe' && (/route="\/shot\//i.test(it.content || '') || /\bid=shot_/i.test(it.content || '')));
    return storyboard ? 'production' : 'website';
}

const planBoards = (items) => (items || []).filter((it) => BOARD_TYPES.includes(it.item_type) && it.content_format === 'wire' && !it.is_starter);

// Every shot on every shot board, numbered the way the storyboard strip numbers frames (manual order first, then text order).
export function shotCards(items) {
    const cards = [];
    for (const board of planBoards(items).filter((it) => !isGenerativeContent(it.content))) {
        let screens = [];
        try { screens = parseWireframe(board.content || '').sourceScreens || []; } catch { screens = []; }
        const meta = readSidecar(board.content || '', 'wire').nodes || {};
        const shots = screens.filter(isShot).map((sc, textIndex) => ({ sc, textIndex, order: Number.isInteger(meta[sc.attrs.id]?.order) ? meta[sc.attrs.id].order : null }));
        const manual = shots.filter((s) => s.order != null).sort((a, b) => a.order - b.order || a.textIndex - b.textIndex);
        const rest = shots.filter((s) => s.order == null);
        [...manual, ...rest].forEach(({ sc }, i) => {
            cards.push({ id: `${board.id}:${sc.attrs.id}`, boardId: Number(board.id), boardTitle: String(board.title || ''), key: sc.attrs.id,
                label: String(sc.label || sc.attrs.id), route: String(sc.attrs.route || ''), number: i + 1, source: String(meta[sc.attrs.id]?.source || '') });
        });
    }
    return cards;
}

// The generative board node a shot's source points at, or null.
export function linkedNode(items, source) {
    const m = /^(\d{1,9}):([A-Za-z][A-Za-z0-9_-]{0,63})$/.exec(String(source || ''));
    if (!m) return null;
    const board = planBoards(items).find((it) => String(it.id) === m[1] && isGenerativeContent(it.content));
    const graph = board ? readGraph(board.content) : null;
    const node = graph?.nodes.find((n) => n.id === m[2]);
    return node ? { board, graph, node } : null;
}

// Which saved image belongs to a shot: the same lookup as the storyboard cards (matchSavedShot in planning/conversation.js),
// against GET /interface-shots: generative output first, then the shot key, then name and route guesses.
const shotSlug = (value) => String(value || '').normalize('NFKD').replace(/[^\w\s-]/g, ' ').trim().toLowerCase().replace(/[\s_]+/g, '-').replace(/-+/g, '-').replace(/^[^a-z]+/, '');
export function savedShotName(status, card) {
    if (!status) return '';
    const saved = new Set(status.saved || []);
    const shots = status.shots && typeof status.shots === 'object' ? status.shots : {};
    const route = String(card.route || '').split(/[?#]/)[0].replace(/\/+$/, '') || '/';
    const candidates = [card.source ? `gen-${String(card.source).replace(':', '-')}` : '', card.key, shotSlug(card.label), shotSlug(route), route.replace(/^\/+/, '').replace(/\//g, '-')].filter(Boolean);
    for (const name of candidates) {
        if (shots[name] || ['.png', '.jpg', '.jpeg', '.webp'].some((ext) => saved.has(`${name}${ext}`))) return name;
    }
    return '';
}

export const nodeTitle = (n) => n.title || `${NODE_KINDS[n.kind]?.label || 'Node'} ${String(n.id).slice(1)}`;

// Image inputs a run sends, as the generative board's Run does: wired image outputs, then the node's shot inputs.
export function runRefs(graph, node) {
    return [
        ...graph.wires.filter((w) => w.to === node.id).map((w) => graph.nodes.find((n) => n.id === w.from)).filter((src) => src?.output?.key && src.kind !== 'video').map((src) => src.output.key),
        ...(node.shot_inputs || []).map((s) => s.shot),
    ];
}

// Stored stage, else Concept. A card in Generate whose linked node has a take newer than the move to Generate is in Review.
export function cardStage(card, stages, items) {
    const saved = stages?.[card.id];
    const stage = STAGE_IDS.has(saved?.stage) ? saved.stage : 'concept';
    if (stage !== 'generate') return { stage, autoReview: false };
    const at = Date.parse(linkedNode(items, card.source)?.node?.output?.at || '');
    const since = Date.parse(saved?.generate_at || '');
    return Number.isFinite(at) && Number.isFinite(since) && at > since ? { stage: 'review', autoReview: true } : { stage, autoReview: false };
}

// ---- the board ----------------------------------------------------------------------------------------------------
// actions: { api, escapeHtml, toast, confirmAction }. render(board, lanesNode, rerender) returns 'website' when the
// board belongs to the existing ticket Kanban, otherwise it has drawn the production board (or its loading state).
export function createProductionBoard(actions) {
    const esc = actions.escapeHtml;
    let workspaces = null;
    let workspacesLoad = null;
    const entries = new Map();   // board key -> { type, workspaceId, setup, items, stages, error, at, loading }
    const running = new Set();   // card ids with a run in flight
    const thumbs = new Map();    // "<ws>:<key>" -> Promise<object URL | ''>

    function loadWorkspaces() {
        workspacesLoad ||= actions.api('/workflows/studio/plan-workspaces')
            .then((res) => { workspaces = res?.items || []; })
            .catch(() => { workspaces = []; })
            .finally(() => { workspacesLoad = null; });
        return workspacesLoad;
    }

    async function load(boardKey) {
        const entry = entries.get(boardKey) || {};
        entries.set(boardKey, entry);
        if (entry.loading) return entry.loading;
        entry.loading = (async () => {
            try {
                if (!workspaces) await loadWorkspaces();
                const ws = workspaces.find((w) => w.board_key === boardKey);
                if (!ws) { Object.assign(entry, { type: 'website', at: Date.now(), error: false }); return; }
                const base = `/workflows/studio/plan-workspaces/${Number(ws.id)}`;
                const [setup, detail] = await Promise.all([actions.api(`${base}/setup`).catch(() => null), actions.api(base)]);
                const items = detail?.items || [];
                const type = planBoardType(setup, items);
                const [stagesRes, shotStatus] = type === 'production'
                    ? await Promise.all([actions.api(`${base}/production-stages`), actions.api(`${base}/interface-shots`).catch(() => null)])
                    : [null, null];
                Object.assign(entry, { type, workspaceId: Number(ws.id), setup: setup || {}, items, stages: stagesRes?.stages || {}, shotStatus, at: Date.now(), error: false });
            } catch {
                // A plan that cannot be read keeps the board it had; with nothing known yet the ticket Kanban shows.
                Object.assign(entry, { type: entry.type === 'production' ? 'production' : 'website', error: entry.type === 'production', at: Date.now() });
            } finally {
                entry.loading = null;
            }
        })();
        return entry.loading;
    }

    // The page CSP allows data: images but not blob: (img-src 'self' data: https: http:), so thumbnails become data URLs.
    const dataUrl = (blob) => new Promise((resolve) => { const reader = new FileReader(); reader.onload = () => resolve(String(reader.result || '')); reader.onerror = () => resolve(''); reader.readAsDataURL(blob); });
    function fetchThumb(workspaceId, key) {
        const id = `${workspaceId}:${key}`;
        if (!thumbs.has(id)) {
            const token = document.querySelector('meta[name="decisionsai-internal-api-token"]')?.content || '';
            thumbs.set(id, fetch(`/api/workflows/studio/plan-workspaces/${workspaceId}/interface-shots/${encodeURIComponent(key)}?thumb=1`, { headers: token ? { 'X-DecisionsAI-Internal-Token': token } : {}, credentials: 'same-origin' })
                .then((res) => (res.ok ? res.blob() : null)).then((blob) => (blob?.size ? dataUrl(blob) : '')).catch(() => '')
                .then((url) => { if (!url) thumbs.delete(id); return url; }));
        }
        return thumbs.get(id);
    }
    async function thumbUrl(entry, card) {
        const name = savedShotName(entry.shotStatus, card);
        return name ? fetchThumb(entry.workspaceId, name) : '';
    }

    // Card footer source label: the storyboard board name without its "Storyboard - " prefix, so it fits the narrow columns.
    const shortBoardName = (title) => String(title || '').replace(/^\s*storyboard\s*[-–—:]\s*/i, '').trim() || String(title || '');

    function cardHtml(entry, card) {
        const link = linkedNode(entry.items, card.source);
        const busy = running.has(card.id);
        const linkText = link ? `${link.board.title || 'Generative board'} › ${nodeTitle(link.node)}` : card.source ? 'Linked node missing' : 'No generated clip yet';
        return `<article class="development-kanban-card production-card" draggable="${busy ? 'false' : 'true'}" tabindex="0" data-production-card="${esc(card.id)}" aria-label="${esc(`Shot ${card.number}: ${card.label}`)}${busy ? ', generating' : ''}" aria-busy="${busy}">
            <div class="production-card-thumb"><img alt="" draggable="false" data-production-thumb="${esc(card.id)}" hidden><span class="iface-shot-missing" data-production-thumb-empty>${savedShotName(entry.shotStatus, card) ? '' : 'No frame yet'}</span></div>
            <div class="development-kanban-card-copy"><span class="production-card-title"><span class="production-card-number">${card.number}</span><strong title="${esc(card.label)}">${esc(card.label)}</strong>${busy ? '<span class="kanban-run-status running green" role="img" aria-label="Generating" title="Generating"><span aria-hidden="true"></span></span>' : ''}</span></div>
            <footer><span title="${esc(card.boardTitle)}">${esc(shortBoardName(card.boardTitle))}</span><span title="${esc(linkText)}">${esc(linkText)}</span></footer>
        </article>`;
    }

    function draw(entry, lanesNode) {
        lanesNode.classList.remove('list-view');
        if (entry.error && !entry.items) {
            lanesNode.innerHTML = '<div class="development-kanban-empty" role="alert">Could not load this plan. Reload to try again.</div>';
            return;
        }
        const cards = shotCards(entry.items);
        if (!cards.length) {
            lanesNode.innerHTML = '<div class="development-kanban-empty">This storyboard has no shots yet. Add shots on the Plan Storyboard tab.</div>';
            return;
        }
        const placed = cards.map((card) => ({ card, ...cardStage(card, entry.stages, entry.items) }));
        lanesNode.innerHTML = PRODUCTION_STAGES.map((stage) => {
            const list = placed.filter((p) => p.stage === stage.id);
            return `<section class="development-kanban-lane" data-production-lane="${stage.id}">
                <header><strong>${esc(stage.label)}</strong><span>${list.length}</span></header>
                <div class="development-kanban-card-list" data-production-dropzone="${stage.id}">${list.map((p) => cardHtml(entry, p.card)).join('')}</div>
            </section>`;
        }).join('');
        const byId = new Map(cards.map((card) => [card.id, card]));
        lanesNode.querySelectorAll('[data-production-thumb]').forEach((img) => {
            const card = byId.get(img.dataset.productionThumb);
            if (card) thumbUrl(entry, card).then((url) => {
                if (!img.isConnected) return;
                const empty = img.nextElementSibling;
                if (url) { img.onerror = () => { img.hidden = true; if (empty) { empty.hidden = false; empty.textContent = 'No frame yet'; } }; img.src = url; img.hidden = false; if (empty) empty.hidden = true; }
                else if (empty) empty.textContent = 'No frame yet';
            });
        });
        // A take that landed while the card sat in Generate (run here or on the generative board) moves it to Review.
        placed.filter((p) => p.autoReview).forEach((p) => saveStage(entry, p.card, 'review').catch(() => {}));
    }

    async function saveStage(entry, card, stage) {
        const res = await actions.api(`/workflows/studio/plan-workspaces/${entry.workspaceId}/production-stages`, { method: 'PUT', body: { board_id: card.boardId, shot_key: card.key, stage } });
        entry.stages = { ...entry.stages, [card.id]: { stage: res.stage, generate_at: res.generate_at || '', updated_at: res.updated_at || '' } };
        return res;
    }

    // Save the take on the node, the way the generative board does after a run (revision-checked PATCH of its text).
    async function saveTake(entry, boardId, nodeId, res) {
        for (let attempt = 0; attempt < 2; attempt += 1) {
            const detail = await actions.api(`/workflows/studio/plan-workspaces/${entry.workspaceId}`);
            entry.items = detail?.items || entry.items;
            const item = (entry.items || []).find((it) => String(it.id) === String(boardId));
            if (!item) throw new Error('That generative board is no longer in this plan.');
            const graph = readGraph(item.content);
            const node = graph.nodes.find((n) => n.id === nodeId);
            if (!node) throw new Error('That node is no longer on the board.');
            if (node.kind === 'llm') { if (typeof res?.text === 'string') node.output_text = res.text; }
            else node.output = { key: res.screen_key, at: res.captured_at || new Date().toISOString() };
            try {
                const updated = await actions.api(`/workflows/studio/plan-items/${encodeURIComponent(item.id)}`, { method: 'PATCH', body: { content: writeGraph(item.content || '', graph), expected_revision: item.revision_count == null ? null : Number(item.revision_count) } });
                Object.assign(item, updated);
                return;
            } catch (error) {
                if (error?.status !== 409 || attempt) throw error;
            }
        }
    }

    function runRequest(entry, link, dryRun) {
        const { board, graph, node } = link;
        const key = outputKey(board.id, node.id);
        const prompt = compilePrompt(graph, node);
        const refs = runRefs(graph, node);
        const base = `/workflows/studio/plan-workspaces/${entry.workspaceId}`;
        if (node.kind === 'video' || node.kind === 'llm') {
            return actions.api(`${base}/generative-run`, { method: 'POST', body: { screen_key: key, model_id: node.model, prompt, reference_screens: refs, dry_run: dryRun } });
        }
        return actions.api(`${base}/regenerate-frame`, { method: 'POST', body: { screen_key: key, shot_label: nodeTitle(node), note: prompt, board_consistency: entry.setup?.pinned_notes || '', save_consistency: false, model_id: node.model, reference_screens: refs, dry_run: dryRun } });
    }

    // Drop on Generate: price the linked node, Confirm, run, save the take, then Review. Any stop leaves the card where it was.
    async function generate(entry, card, from, rerender) {
        const link = linkedNode(entry.items, card.source);
        if (!link) return actions.toast(card.source ? 'The generative node linked to this shot is gone. Link the shot again.' : 'This shot has no linked generative node. Link one from a generative board first.', 'error');
        const { node } = link;
        if (!['image', 'video'].includes(node.kind)) return actions.toast(`${nodeTitle(node)} does not make a take. Link an image or video node.`, 'error');
        if (!node.model) return actions.toast(`Choose a model for ${nodeTitle(node)} on the generative board first.`, 'error');
        if (!compilePrompt(link.graph, node)) return actions.toast(`Add direction text to ${nodeTitle(node)}, or wire a prompt node in.`, 'error');
        let price;
        try { price = await runRequest(entry, link, true); }
        catch (error) { return actions.toast(error?.message || 'Could not price this run.', 'error'); }
        if (price?.available === false) return actions.toast(`${price.model_name || node.model} is not configured on this server.`, 'error');
        const cost = costText({ cost_usd: price?.estimated_cost_usd, cost_label: price?.cost_label });
        const confirmed = await actions.confirmAction({
            title: 'Run generative node',
            message: `Run ${nodeTitle(node)} with ${price?.model_name || node.model}? Estimated cost: ${cost}.`,
            confirmLabel: 'Confirm run',
        });
        if (!(typeof confirmed === 'object' ? confirmed?.confirmed : confirmed)) return undefined;
        running.add(card.id);
        try {
            await saveStage(entry, card, 'generate');
            rerender();
            const res = await runRequest(entry, linkedNode(entry.items, card.source) || link, false);
            await saveTake(entry, link.board.id, node.id, res);
            [res?.screen_key, outputKey(link.board.id, node.id)].filter(Boolean).forEach((key) => thumbs.delete(`${entry.workspaceId}:${key}`));
            entry.shotStatus = await actions.api(`/workflows/studio/plan-workspaces/${entry.workspaceId}/interface-shots`).catch(() => entry.shotStatus);
            await saveStage(entry, card, 'review');
        } catch (error) {
            actions.toast(error?.message || 'The run failed.', 'error');
            await saveStage(entry, card, from).catch(() => {});
        } finally {
            running.delete(card.id);
            rerender();
        }
        return undefined;
    }

    function bind(entry, lanesNode, rerender) {
        lanesNode.querySelectorAll('[data-production-card]').forEach((card) => {
            card.addEventListener('dragstart', (event) => {
                if (running.has(card.dataset.productionCard)) { event.preventDefault(); return; }
                event.dataTransfer.effectAllowed = 'move';
                event.dataTransfer.setData('text/decisions-production-card', card.dataset.productionCard);
                card.classList.add('dragging');
            });
            card.addEventListener('dragend', () => card.classList.remove('dragging'));
        });
        lanesNode.querySelectorAll('[data-production-dropzone]').forEach((zone) => {
            zone.addEventListener('dragover', (event) => {
                if (!event.dataTransfer.types.includes('text/decisions-production-card')) return;
                event.preventDefault();
                event.dataTransfer.dropEffect = 'move';
                zone.classList.add('drag-over');
            });
            zone.addEventListener('dragleave', () => zone.classList.remove('drag-over'));
            zone.addEventListener('drop', async (event) => {
                event.preventDefault();
                zone.classList.remove('drag-over');
                const id = event.dataTransfer.getData('text/decisions-production-card');
                const card = shotCards(entry.items).find((c) => c.id === id);
                const to = zone.dataset.productionDropzone;
                if (!card || !STAGE_IDS.has(to) || running.has(card.id)) return;
                const from = cardStage(card, entry.stages, entry.items).stage;
                if (from === to) return;
                if (to === 'generate') { await generate(entry, card, from, rerender); return; }
                const before = entry.stages;
                entry.stages = { ...entry.stages, [card.id]: { ...(entry.stages[card.id] || {}), stage: to } };
                rerender();
                try { await saveStage(entry, card, to); }
                catch (error) { entry.stages = before; actions.toast(error?.message || 'Could not move the shot.', 'error'); rerender(); }
            });
        });
    }

    function render(board, lanesNode, rerender) {
        const entry = entries.get(board.key);
        const fresh = entry?.type && Date.now() - entry.at < (entry.type === 'production' ? 10000 : 30000);
        if (!fresh && !entry?.loading) {
            const before = entry?.type;
            load(board.key).then(() => {
                const now = entries.get(board.key);
                if (now.type === 'production' || before !== now.type) rerender();
            });
        }
        const known = entries.get(board.key);
        if (!known?.type) {
            lanesNode.classList.remove('list-view');
            lanesNode.innerHTML = '<div class="development-kanban-empty">Loading board...</div>';
            return 'loading';
        }
        if (known.type !== 'production') return 'website';
        draw(known, lanesNode);
        bind(known, lanesNode, rerender);
        return 'production';
    }

    return { render };
}
