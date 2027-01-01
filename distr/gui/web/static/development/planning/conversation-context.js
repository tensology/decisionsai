import { isMainBoardContent, readBoardDuration, readGraph, NODE_KINDS } from './generative-board.js?v=20270110-lepton1';
import { parseWireframe } from './wireframe.js?v=20270114-deterministic1';
import { pageCaptureFor } from './page-captures.js?v=20270112-pencil1';
import { buildIfaceModel, storyboardOrder } from './iface-model.js?v=20270112-pencil1';
import { readSidecar } from './flow-meta.js?v=20261214-cutroom3';

export function createConversationContext({ root, esc, current, selected, isStoryboardWorkspace, parseShotTiming, planBoards, genBoards, shotBoardItems }) {
    const STUDIO_LABELS = { canvas_node: 'Canvas node', storyboard_shot: 'Storyboard shot', timeline_clip: 'Timeline clip', timeline_audio: 'Timeline audio', timeline_step: 'Guide step', timeline_layer: 'Timeline layer' };
    const studioClip = (text, max = 240) => { const s = String(text ?? '').replace(/\s+/g, ' ').trim(); return s.length > max ? `${s.slice(0, max - 1)}…` : s; };
    function liveStudioContext(session) {
        const ctx = session.studioContext;
        if (!ctx) return null;
        try { return ctx.alive() ? ctx : null; } catch { return null; }
    }
    function buildVisualContextPayload(session) {
        const vc = session.visualContext;
        if (!vc) return null;
        if (vc.kind === 'canvas') {
            const screens = Array.isArray(vc.selected_screens) ? vc.selected_screens : [];
            return screens.length ? { selected_screens: screens } : null;
        }
        if (vc.kind === 'studio') {
            const elements = Array.isArray(vc.elements) ? vc.elements : [];
            const studioPins = Array.isArray(vc.pins) ? vc.pins : [];
            const sceneDiff = vc.scene_diff && vc.scene_diff.has_changes ? vc.scene_diff : null;
            if (!elements.length && !studioPins.length && !sceneDiff) return null;
            return {
                screen: vc.screen || null,
                elements,
                pins: studioPins,
                ...(sceneDiff ? { scene_diff: sceneDiff, agent_prompt: vc.agent_prompt || '' } : {}),
            };
        }
        return null;
    }
    function formatVisualContextChip(vc) {
        if (!vc) return null;
        if (vc.kind === 'canvas') {
            const screens = Array.isArray(vc.selected_screens) ? vc.selected_screens : [];
            if (!screens.length) return null;
            const title = screens.map((s) => `${s.label || s.id}${s.route ? ` (${s.route})` : ''}`).join(', ');
            return {
                kind: 'canvas',
                text: `${screens.length} screen${screens.length === 1 ? '' : 's'} selected`,
                title,
            };
        }
        if (vc.kind === 'studio') {
            const elements = Array.isArray(vc.elements) ? vc.elements : [];
            const studioPins = Array.isArray(vc.pins) ? vc.pins : [];
            const sceneDiff = vc.scene_diff && vc.scene_diff.has_changes ? vc.scene_diff : null;
            if (!elements.length && !studioPins.length && !sceneDiff) return null;
            const parts = [sceneDiff && !elements.length && !studioPins.length
                ? `OpenPencil: ${vc.screen?.route || vc.screen?.label || 'Page'}`
                : `Live: ${vc.screen?.route || vc.screen?.label || 'Page'}`];
            if (sceneDiff) {
                const n = Number(sceneDiff.total_changes || 0);
                parts.push(`.pen diff (${n} edit${n === 1 ? '' : 's'})`);
            }
            if (elements.length) parts.push(`${elements.length} element${elements.length === 1 ? '' : 's'}`);
            if (studioPins.length) parts.push(`${studioPins.length} pin${studioPins.length === 1 ? '' : 's'}`);
            const hint = elements[0]?.source_hint?.file
                ? `${String(elements[0].source_hint.file).split('/').pop()}:${elements[0].source_hint.line}`
                : (studioPins.find((p) => p.source_hint?.file)?.source_hint
                    ? (() => {
                        const h = studioPins.find((p) => p.source_hint?.file).source_hint;
                        return `${String(h.file).split('/').pop()}:${h.line}`;
                    })()
                    : '');
            if (hint) parts.push(hint);
            return {
                kind: 'studio',
                text: parts.join(' · '),
                title: sceneDiff?.summary ? `${parts.join(' · ')} (${sceneDiff.summary})` : parts.join(' · '),
            };
        }
        return null;
    }
    function paintStudioContext(session) {
        if (!current(session)) return;
        const slot = root.querySelector('#plan-studio-context');
        if (!slot) return;
        const ctx = liveStudioContext(session);
        const outline = buildBoardSitemapSummary(session);
        const visualChip = formatVisualContextChip(session.visualContext);
        if (!ctx && !outline && !visualChip) { slot.replaceChildren(); return; }
        const outlineChip = outline ? `<span class="context-chip" data-board-sitemap="${esc(outline.kind)}"><span title="The assistant can see this board's outline">${esc(outline.chip)}</span></span>` : '';
        const visualChipHtml = visualChip
            ? `<span class="context-chip plan-visual-context-chip" data-visual-context="${esc(visualChip.kind)}"><span title="${esc(visualChip.title)}">${esc(visualChip.text)}</span><button type="button" data-clear-visual-context aria-label="Clear visual selection context" title="Clear visual selection">×</button></span>`
            : '';
        const label = ctx ? `${STUDIO_LABELS[ctx.surface]} · ${ctx.title}` : '';
        slot.innerHTML = outlineChip + visualChipHtml + (ctx ? `<span class="context-chip" data-studio-context="${esc(ctx.surface)}"><span title="${esc(label)}">${esc(label)}</span><button type="button" data-clear-studio-context aria-label="Clear ${esc(STUDIO_LABELS[ctx.surface])} context" title="Clear selection context">×</button></span>` : '');
        const clear = slot.querySelector('[data-clear-studio-context]');
        if (clear) clear.onclick = () => { session.studioContext = null; paintStudioContext(session); };
        const clearVisual = slot.querySelector('[data-clear-visual-context]');
        if (clearVisual) clearVisual.onclick = () => { session.visualContext = null; paintStudioContext(session); };
    }
    const canvasNodeFields = (boardId, node) => ({ board_id: boardId, item_id: node.id, title: node.title || `${NODE_KINDS[node.kind].label} ${node.id.slice(1)}`, kind: node.kind, notes: studioClip(node.text) });
    const timelineClipFields = (clip, index) => ({ board_id: clip.board, item_id: clip.node?.key ?? null, title: clip.caption || `Shot ${index + 1}`, notes: studioClip(clip.note), start_s: Math.round(clip.start * 100) / 100, end_s: Math.round(clip.end * 100) / 100 });
    // fields = null means "nothing selected on this surface": it only clears a chip that surface owns.
    // restore: the surface was rebuilt with the same item still selected, so re-attach an existing chip to the new element;
    // it never creates one, so a chip the user cleared stays cleared.
    function setStudioContext(session, surface, fields, alive, { restore = false } = {}) {
        if (restore) {
            const held = session.studioContext;
            if (fields && held && held.surface === surface && String(held.fields.board_id ?? '') === String(fields.board_id ?? '') && held.fields.item_id === fields.item_id) {
                Object.assign(held, { title: studioClip(fields.title, 80) || STUDIO_LABELS[surface], fields, alive });
            }
            paintStudioContext(session);
            return;
        }
        if (!fields) { if (session.studioContext?.surface === surface) session.studioContext = null; }
        else session.studioContext = { surface, title: studioClip(fields.title, 80) || STUDIO_LABELS[surface], fields, alive };
        paintStudioContext(session);
    }
    function studioContextPrefix(ctx) {
        return ctx ? `[Studio context: ${JSON.stringify({ surface: ctx.surface, ...ctx.fields })}]\n\n` : '';
    }

    // ---- Board outline for the agent --------------------------------------------------------------------------------
    // A compact, read-only outline of the board the user is looking at: pages, sections and routes on a website or app board;
    // shots, timings and generative nodes on a video board. It shows as one chip above the composer and rides along with each
    // message as a single-line prefix (the message route takes no extra fields), the same way the studio selection does.
    const OUTLINE_MAX = 1800;
    const OUTLINE_PREFIX = /^\[Board sitemap: [^\n]*\]\n\n/m;
    const CUTROOM_PREFIX = /^\[Cutroom context: [^\n]*\]\n\n/m;
    const withoutBoardOutline = (text) => String(text ?? '').replace(OUTLINE_PREFIX, '').replace(CUTROOM_PREFIX, '');
    const plural = (n, word) => n + ' ' + word + (n === 1 ? '' : 's');
    function websiteSitemapModel(session) {
        const ws = session.workspace;
        const wires = planBoards(session);
        const item = (session.tab === 'wireframes' ? selected(session) : null) || wires.find((it) => it.item_type !== 'reviewed_stencil') || wires[0] || null;
        let parsed = null;
        try { parsed = item ? parseWireframe(item.content || '') : null; } catch { parsed = null; }
        const screens = parsed?.screens || [];
        const hasRoutes = ws.sitemap?.nodes?.some((n) => n.kind === 'page' && n.route);
        const mapScreens = hasRoutes && (item?.content || '').includes('heading "No route table detected"') ? screens.filter((s) => s.label !== 'No routes found' || s.attrs?.route) : screens;
        return buildIfaceModel({ sitemap: ws.sitemap, screens: mapScreens, captures: pageCaptureFor(ws), meta: readSidecar(item?.content || '', 'wire').nodes, source: item?.content || '' });
    }
    // Drops list entries (and says how many) until the one-line JSON fits, so a big board can never flood the context.
    function fitOutline(data, listKeys) {
        for (const key of listKeys) {
            const full = data[key];
            let keep = full.length;
            while (JSON.stringify(data).length > OUTLINE_MAX && keep > 0) {
                keep = Math.floor(keep * 0.8);
                data[key] = full.slice(0, keep);
                data[key + '_omitted'] = full.length - keep;
            }
            if (JSON.stringify(data).length <= OUTLINE_MAX) break;
        }
        return data;
    }
    function computeBoardOutline(session) {
        const ws = session.workspace;
        const name = studioClip(session.board?.title || ws.board_name || 'Plan', 80);
        if (isStoryboardWorkspace(session)) {
            const shots = [];
            let duration = null;
            for (const board of shotBoardItems(session)) {
                let parsed;
                try { parsed = parseWireframe(board.content || ''); } catch { continue; }
                const meta = readSidecar(board.content || '', 'wire').nodes;
                const model = buildIfaceModel({ sitemap: ws.sitemap, screens: parsed?.screens || [], captures: pageCaptureFor(ws), meta, source: board.content || '' });
                if (duration == null && isMainBoardContent(board.content)) duration = readBoardDuration(board.content);
                for (const node of storyboardOrder(model.nodes)) {
                    const timing = parseShotTiming(node, board.content || '');
                    const caption = String(node.label || '').replace(/\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i, '');
                    shots.push(shots.length + 1 + '. ' + studioClip(caption, 60) + ' ' + Math.round(timing.start_s * 100) / 100 + '-' + Math.round(timing.end_s * 100) / 100 + 's');
                }
            }
            const graphs = genBoards(session).map((board) => readGraph(board.content || ''));
            const nodes = graphs.flatMap((graph) => graph.nodes.map((n) => n.id + ' ' + (NODE_KINDS[n.kind]?.label || n.kind) + (n.title ? ': ' + studioClip(n.title, 40) : '')));
            if (!shots.length && !nodes.length) return null;
            const data = { board: name, type: 'video', shots: shots.length, duration_s: duration != null ? Math.round(duration * 100) / 100 : null, generative_nodes: nodes.length, generative_wires: graphs.reduce((sum, graph) => sum + graph.wires.length, 0), shot_list: shots, node_list: nodes };
            const chip = 'Storyboard visible \u00b7 ' + plural(shots.length, 'shot') + (nodes.length ? ' \u00b7 ' + plural(nodes.length, 'node') : '');
            return { kind: 'storyboard', chip, data: fitOutline(data, ['shot_list', 'node_list']) };
        }
        const model = websiteSitemapModel(session);
        const nodes = (model?.nodes || []).filter((n) => n.lane !== 'guidance');
        const pages = nodes.filter((n) => n.kind !== 'endpoint');
        if (!pages.length) return null;
        const keys = new Set(nodes.map((n) => n.key));
        const links = (model.edges || []).filter((e) => e.kind !== 'parent' && !e.chrome && keys.has(e.from) && keys.has(e.to)).length;
        const sections = {};
        for (const n of nodes) sections[n.lane || 'other'] = (sections[n.lane || 'other'] || 0) + 1;
        const routes = [...new Set(pages.map((n) => String(n.route || n.label || '')).filter(Boolean))].sort();
        const data = { board: name, type: session.planSetup?.plan_type || 'website', pages: pages.length, endpoints: nodes.length - pages.length, signed_in_pages: pages.filter((n) => n.access && n.access !== 'public').length, sections, links, routes };
        return { kind: 'sitemap', chip: 'Sitemap visible \u00b7 ' + plural(pages.length, 'page'), data: fitOutline(data, ['routes']) };
    }
    // fresh: true skips the cache (used when sending). The cache key changes whenever a board item, the sitemap or the tab does.
    function buildBoardSitemapSummary(session, { fresh = false } = {}) {
        const ws = session?.workspace;
        if (!ws || !Array.isArray(ws.items)) return null;
        const key = ws.items.map((it) => it.id + ':' + (it.revision_count ?? '') + ':' + (it.content || '').length).join(',') + '|' + (ws.sitemap?.nodes?.length || 0) + '|' + session.tab + '|' + (session.selection?.wireframes ?? '');
        if (!fresh && session.outlineCache?.key === key) return session.outlineCache.value;
        let value = null;
        try { value = computeBoardOutline(session); } catch { value = null; }
        if (value) value.text = '[Board sitemap: ' + JSON.stringify(value.data) + ']\n\n';
        session.outlineCache = { key, value };
        return value;
    }

    function buildCutroomContextPrefix(session) {
        if (!session?.timelineOpen || !session?.activeTimeline) return '';
        let st = null;
        try { st = session.activeTimeline.getState?.(); } catch { st = null; }
        if (!st) return '';
        const t = Number(st.time) || 0;
        const boards = shotBoardItems(session);
        const activeClip = (st.clips || []).find((c) => t >= c.start - 1e-6 && t < c.end - 1e-6) || (st.clips || [])[0] || null;
        const board = boards.find((b) => String(b.id) === String(activeClip?.board)) || boards[0] || null;
        const boardId = board?.id ?? null;
        const activeLayers = (st.layers || []).filter((l) => {
            const ls = Number(l.start) || 0;
            const le = ls + Math.max(0.05, Number(l.duration) || 2);
            return (boardId != null && String(l._boardId ?? boardId) === String(boardId)) || (t >= ls - 1e-6 && t < le - 1e-6);
        });
        const compactLayers = activeLayers.slice(0, 12).map((l) => ({
            id: l.id,
            kind: l.kind,
            lane: l.lane || null,
            name: l.name || null,
            start: Math.round((Number(l.start) || 0) * 100) / 100,
            duration: Math.round((Number(l.duration) || 0) * 100) / 100,
            ...(l.stem ? { stem: l.stem } : {}),
            ...(l.entity_kind ? { entity_kind: l.entity_kind } : {}),
            ...(l.camera_move ? { camera_move: l.camera_move } : {}),
            ...(l.blend_path ? { blend_path: l.blend_path } : {}),
            ...(l.export_media_path || l.mov_path ? { export_media_path: l.export_media_path || l.mov_path } : {}),
            ...(l.webm_path || l.media_path ? { media_path: l.media_path || l.webm_path } : {}),
            ...(Array.isArray(l.lines) ? { lines: l.lines.slice(0, 8) } : {}),
            ...(Array.isArray(l.steps) && (l.id === st.selectedLayerId || String(l._boardId ?? '') === String(boardId ?? ''))
                ? { steps: l.steps.map((s, idx) => ({ index: idx, time: s[0], title: s[1], body: s[2] })) }
                : {}),
        }));
        const pfIssues = Array.isArray(session.cutroomPreflight?.issues) ? session.cutroomPreflight.issues : [];
        const payload = {
            playhead_s: Math.round(t * 100) / 100,
            fps: st.fps || 30,
            production_mode: session.planSetup?.production_mode || null,
            available_3d_templates: ['3d-device-frame', '3d-camera-tilt', '3d-floating-hero'],
            available_blend_files: session.cutroomPreflight?.blend_files || [],
            preflight_warnings: pfIssues.slice(0, 6).map((i) => ({ code: i.code, message: i.detail || i.message || '', time: i.time ?? null })),
            board_id: boardId,
            board_title: board?.title || null,
            expected_revision: board?.revision_count ?? null,
            selected_layer_id: st.selectedLayerId ?? null,
            selected_step_index: st.selectedStepIndex ?? null,
            layers: compactLayers,
        };
        return `[Cutroom context: ${JSON.stringify(payload)}]\n\n`;
    }


    return { studioClip, liveStudioContext, buildVisualContextPayload, formatVisualContextChip, paintStudioContext, canvasNodeFields, timelineClipFields, setStudioContext, studioContextPrefix, withoutBoardOutline, plural, websiteSitemapModel, fitOutline, computeBoardOutline, buildBoardSitemapSummary, buildCutroomContextPrefix };
}

export async function fetchBuildSceneRef(api, url, screenKey) {
    if (!screenKey) return { sceneRef: null, block: '' };
    try {
        const docRes = await api(url);
        if (!docRes?.revision) return { sceneRef: null, block: '' };
        const sceneRef = {
            screen_id: docRes.screen_id || screenKey,
            scene_revision: docRes.revision,
            scene_digest: docRes.digest || '',
            scene_path: docRes.scene_path || '',
        };
        const block = `\n\n## Selected Design Revision\n- Screen ID: \`${sceneRef.screen_id}\`\n- Revision: \`${sceneRef.scene_revision}\`\n- Digest: \`${sceneRef.scene_digest}\`\n- Scene path: \`${sceneRef.scene_path}\``;
        return { sceneRef, block };
    } catch {
        return { sceneRef: null, block: '' };
    }
}

export async function confirmDesignBuild(api, host, url, page, route, label, description, sceneRef) {
    const body = { require_design: true, pages: [{ route, label, changeState: page.attrs?.change === 'add' ? 'new' : 'updating', description, ...sceneRef }] };
    const review = await api(url, {method:'POST', body:{...body,preview_only:true}});
    if (!review.previews?.length) throw Error('Could not verify the build scope.');
    if (!window.confirm('Send this revision to Build?\n\n'+review.previews.join('\n'))) return;
    const res = await api(url, {method:'POST',body});
    const createdTicket = res?.created?.[0] || res?.skipped?.[0] || null;
    if (createdTicket?.id) {
        const msg = res?.created?.length
            ? `Created Build ticket #${createdTicket.id}: ${createdTicket.title}`
            : `Build ticket #${createdTicket.id} already exists on board.`;
        host.toast?.(msg, 'success');
    } else {
        host.toast?.('Sent page handoff to Build backlog.', 'success');
    }
}
