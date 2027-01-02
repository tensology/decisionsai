// Shot Timeline & Interface Shot Loader extracted from conversation.js (Stage 4 Deepening).
// Pure host module: receives explicit closure dependencies via `ctx` so the
// shot timeline + shot loader subsystem stays isolated and testable.

import { parseWireframe } from './wireframe.js?v=20270114-deterministic1';
import { pageCaptureFor } from './page-captures.js?v=20270112-pencil1';
import { parseReferences } from './film-bible.js?v=20261207-slice3b';
import { readSidecar, writeSidecar, slugId, updateNodeMeta } from './flow-meta.js?v=20261214-cutroom3';
import { buildIfaceModel, layoutIface, storyboardOrder, captureFor } from './iface-model.js?v=20270112-pencil1';
import { createShotTimeline, DEFAULT_END_HOLD, layoutShots } from './shot-timeline.js?v=20270110-lepton1';
import { openAiLayerSuggestDrawer, openContinuityQaDrawer, openBrandKitDrawer, openProgramRenderDrawer } from './layer-editor.js?v=20270114-openpencil1';
import { openFinalRender } from './final-render.js?v=20261225-100x1';
import { openBlenderPreviz } from './blender-previz.js?v=20261213-previz3d';
import { isGenerativeContent, isMainBoardContent, readBoardDuration, readBoardMarkers, setBoardMarkers, readBoardLayers, setBoardLayers, sortStoryboards, readGraph } from './generative-board.js?v=20270110-lepton1';

export function createShotTimelineHost(ctx) {
    const {
        host,
        root,
        api,
        path,
        esc,
        fmtSec,
        parseShotTiming,
        timelineClipFields,
        applyPageSource,
        boardShots,
        genBoards,
        matchSavedShot,
        isStoryboardWorkspace,
        concretePageRoute,
        ensureIfaceLayout,
        mountShotEye,
        openShotModal,
        showShotNotes,
        paintStudioContext,
        setStudioContext,
    } = ctx;

    function mountShotTimeline(session, boards, preview) {
        const shotBoardsList = sortStoryboards(boards.filter((b) => b && !isGenerativeContent(b.content)));
        const primaryBoard = shotBoardsList.find((b) => isMainBoardContent(b.content)) || shotBoardsList[0] || null;
        const shots = [];
        const boardShotKeys = new Map();
        for (const board of shotBoardsList) {
            let parsed;
            try { parsed = parseWireframe(board.content || ''); } catch { continue; }
            const meta = readSidecar(board.content || '', 'wire').nodes;
            const model = buildIfaceModel({ sitemap: session.workspace?.sitemap, screens: parsed?.screens || [], captures: pageCaptureFor(session.workspace), meta, source: board.content || '' });
            const keysForBoard = [];
            for (const node of storyboardOrder(model.nodes)) {
                const timing = parseShotTiming(node, board.content || '');
                const caption = String(node.label || '').replace(/\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i, '');
                const settings = meta[node.screenKey || node.key] || {};
                const shotKey = node.key || node.screenKey || '';
                if (shotKey) keysForBoard.push(shotKey);
                shots.push({
                    board: board.id, boardTitle: board.title || '', caption, note: settings.note || node.note || '',
                    start_s: timing.start_s, end_s: timing.end_s, node,
                    media_path: settings.media_path || '',
                    source_start: Number(settings.source_start) || 0,
                    muted: Boolean(settings.muted),
                    volume: settings.volume != null ? Number(settings.volume) : 1,
                    ...(Array.isArray(settings.camera_keyframes) ? { camera_keyframes: settings.camera_keyframes } : {}),
                    content_type: settings.content_type || '',
                    fade_in: Number(settings.fade_in) || 0,
                    fade_out: Number(settings.fade_out) || 0,
                    join: settings.join || 'cut',
                    mid_frame: settings.mid_frame, end_frame: settings.end_frame, end_hold: settings.end_hold, refs: settings.refs || [],
                });
            }
            boardShotKeys.set(String(board.id), keysForBoard);
        }
        preview.classList.add('plan-timeline-host');
        if (!shots.length) {
            preview.innerHTML = `<div class="plan-canvas-empty"><p><strong>No shots on the timeline yet</strong></p><p class="plan-empty-hint">${boards.length === 1 && boards[0] && isGenerativeContent(boards[0].content) ? 'This is a generative board. Pick a shot board or Continuous stream to see the timeline.' : 'Add shots to a board and they appear here in order.'}</p></div>`;
            session.previewCleanup = () => preview.classList.remove('plan-timeline-host');
            return;
        }

        const boardById = (id) => shotBoardsList.find((b) => String(b.id) === String(id)) || null;
        const laid = layoutShots(shots);
        const boardOffsetById = new Map();
        const boardSpanById = new Map();
        for (const clip of laid.clips) {
            const bid = String(clip.board);
            if (!boardOffsetById.has(bid)) boardOffsetById.set(bid, clip.boardOffset || 0);
            const cur = boardSpanById.get(bid) || { start: clip.start, end: clip.end };
            cur.start = Math.min(cur.start, clip.start);
            cur.end = Math.max(cur.end, clip.end);
            boardSpanById.set(bid, cur);
        }
        const offsetForBoard = (bid) => boardOffsetById.get(String(bid)) || 0;
        const audioAsset = session.planSetup?.assets?.audio || null;
        const audio = audioAsset?.asset_id
            ? { url: `/api${path(session, `/attachments/${encodeURIComponent(audioAsset.asset_id)}`)}`, name: audioAsset.name || 'Audio track' }
            : null;
        const targetDuration = shotBoardsList.length === 1 && primaryBoard ? readBoardDuration(primaryBoard.content) : null;
        const markers = [];
        const layers = [];
        const scenes = [];
        for (const board of shotBoardsList) {
            const bid = String(board.id);
            const bOff = offsetForBoard(bid);
            for (const m of readBoardMarkers(board.content || '')) {
                markers.push({
                    ...m,
                    time: Math.round(((Number(m.time) || 0) + bOff) * 100) / 100,
                    _boardId: board.id,
                    _boardOffset: bOff,
                });
            }
            for (const l of readBoardLayers(board.content || '')) {
                layers.push({
                    ...l,
                    start: Math.round(((Number(l.start) || 0) + bOff) * 1000) / 1000,
                    _boardId: board.id,
                    _boardOffset: bOff,
                });
            }
            const sidecar = readSidecar(board.content || '', 'wire');
            let addedFrameScene = false;
            if (Array.isArray(sidecar.frames) && sidecar.frames.length) {
                try {
                    const parsed = parseWireframe(board.content || '');
                    const bModel = buildIfaceModel({ sitemap: session.workspace?.sitemap, screens: parsed?.screens || [], captures: pageCaptureFor(session.workspace), meta: sidecar.nodes, source: board.content || '' });
                    layoutIface(bModel, { pinned: sidecar.nodes, strip: true });
                    for (const f of sidecar.frames) {
                        const shotKeys = bModel.nodes
                            .filter((n) => (n.x + n.w / 2) >= f.x && (n.x + n.w / 2) <= f.x + f.w && (n.y + n.h / 2) >= f.y && (n.y + n.h / 2) <= f.y + f.h)
                            .map((n) => n.key);
                        scenes.push({ ...f, shotKeys });
                        addedFrameScene = true;
                    }
                } catch {}
            }
            if (!addedFrameScene && shotBoardsList.length > 1) {
                const bKeys = boardShotKeys.get(bid) || [];
                if (bKeys.length) {
                    scenes.push({ id: `board-${board.id}`, title: board.title || `Storyboard ${board.id}`, color: 'orange', shotKeys: bKeys });
                }
            }
        }
        const picker = root.querySelector('.plan-artifact-picker-right');
        const camera = root.querySelector('[data-plan-timeline]');
        const resolveProdMode = () => session.planSetup?.production_mode || (
            (layers.some((l) => Boolean(l.steps) || l.kind === 'card' || l.kind === 'captions' || l.kind === 'hyperframe') && !genBoards(session).length && !session.planSetup?.blender_previz)
                ? 'presentation'
                : 'cinematic_3d'
        );
        const previzButton = document.createElement('button');
        previzButton.type = 'button';
        previzButton.className = 'header-button plan-blender-previz-button';
        previzButton.textContent = 'Blender previz';
        previzButton.setAttribute('aria-haspopup', 'dialog');
        previzButton.hidden = resolveProdMode() === 'presentation';
        const renderButton = document.createElement('button');
        renderButton.type = 'button';
        renderButton.className = 'header-button primary plan-final-render-button';
        renderButton.textContent = 'Render final';
        renderButton.setAttribute('aria-haspopup', 'dialog');
        if (picker) picker.append(previzButton, renderButton);
        else {
            camera?.insertAdjacentElement('afterend', renderButton);
            renderButton.insertAdjacentElement('beforebegin', previzButton);
        }

        let saveQueue = Promise.resolve();
        const enqueueSave = (fn) => {
            const run = saveQueue.then(fn, fn);
            saveQueue = run.catch(() => {});
            return run;
        };

        const liveOffsetForBoard = (bId) => {
            const liveClips = tl?.getState?.()?.clips;
            if (Array.isArray(liveClips) && liveClips.length) {
                const match = liveClips.find((c) => String(c.board) === String(bId));
                if (match && Number.isFinite(Number(match.boardOffset))) return Number(match.boardOffset);
            }
            return offsetForBoard(bId);
        };

        const saveBatchTimings = (edits) => enqueueSave(async () => {
            const byBoard = new Map();
            for (const ed of edits) {
                const list = byBoard.get(ed.board) || [];
                list.push(ed);
                byBoard.set(ed.board, list);
            }
            for (const [bId, list] of byBoard.entries()) {
                const item = boardById(bId);
                if (!item) continue;
                let content = item.content || '';
                const sidecar = readSidecar(content, 'wire');
                const nodes = { ...(sidecar.nodes || {}) };
                let lines = sidecar.body.split('\n');
                const parsed = parseWireframe(content);
                for (const ed of list) {
                    const key = ed.node?.screenKey || ed.node?.key || '';
                    const rangeStr = `${fmtSec(ed.start_s)}s-${fmtSec(ed.end_s)}s`;
                    const baseTitle = String(ed.node?.label || '').replace(/\s*\(\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s\)\s*$/i, '').trim();
                    const nextTitle = `${baseTitle} (${rangeStr})`;
                    const screen = (parsed.sourceScreens || []).find((sc) => String(sc.id) === String(ed.node?.screenId) || sc.attrs?.id === key);
                    if (screen && lines[screen.line - 1] != null) {
                        lines[screen.line - 1] = lines[screen.line - 1].replace(/^(\s*screen\s+)"[^"]*"/, `$1${JSON.stringify(nextTitle)}`);
                        for (let i = screen.line; i < Math.min(lines.length, screen.line + 6); i += 1) {
                            if (/^\s*screen\b/.test(lines[i])) break;
                            lines[i] = lines[i].replace(/\d+(?:\.\d+)?s\s*-\s*\d+(?:\.\d+)?s/i, rangeStr);
                        }
                    }
                    if (key) {
                        const prevNode = nodes[key] || {};
                        const nextNode = { ...prevNode, start_s: ed.start_s, end_s: ed.end_s };
                        if (ed.source_start != null && Number.isFinite(Number(ed.source_start))) {
                            nextNode.source_start = Math.max(0, Math.round(Number(ed.source_start) * 100) / 100);
                        }
                        nodes[key] = nextNode;
                    }
                }
                const finalContent = writeSidecar(lines.join('\n'), 'wire', nodes);
                await applyPageSource(session, item, finalContent, null, { render: false });
            }
        });

        const splitClip = (clip, splitLocal) => enqueueSave(async () => {
            const item = boardById(clip.board);
            if (!item) return;
            const localStart = Math.round((clip.start - (clip.boardOffset || 0)) * 100) / 100;
            const localEnd = Math.round((clip.end - (clip.boardOffset || 0)) * 100) / 100;
            const baseCaption = String(clip.caption || 'Shot').trim();
            const newId = slugId(`${baseCaption}_b_${Date.now().toString(36).slice(-3)}`);
            const rangeA = `${fmtSec(localStart)}s-${fmtSec(splitLocal)}s`;
            const rangeB = `${fmtSec(splitLocal)}s-${fmtSec(localEnd)}s`;
            const sidecar = readSidecar(item.content || '', 'wire');
            const nodes = { ...(sidecar.nodes || {}) };
            const key = clip.node?.screenKey || clip.node?.key || '';
            const prevMeta = (key && nodes[key]) ? nodes[key] : {};
            let lines = sidecar.body.split('\n');
            const parsed = parseWireframe(item.content || '');
            const screen = (parsed.sourceScreens || []).find((sc) => String(sc.id) === String(clip.node?.screenId) || sc.attrs?.id === key);
            if (screen && lines[screen.line - 1] != null) {
                lines[screen.line - 1] = lines[screen.line - 1].replace(/^(\s*screen\s+)"[^"]*"/, `$1${JSON.stringify(`${baseCaption} (${rangeA})`)}`);
            }
            const newBlock = `\nscreen ${JSON.stringify(`${baseCaption} B (${rangeB})`)} id=${newId} route="/shot/${newId}"\n  header ${JSON.stringify(`${baseCaption} B · ${rangeB}`)}\n`;
            const origSourceStart = Number(prevMeta.source_start ?? clip.source_start ?? 0) || 0;
            const splitSourceStart = Math.max(0, Math.round((origSourceStart + Math.max(0, splitLocal - localStart)) * 100) / 100);
            if (key) nodes[key] = { ...prevMeta, start_s: localStart, end_s: splitLocal };
            nodes[newId] = {
                ...prevMeta,
                start_s: splitLocal,
                end_s: localEnd,
                ...(prevMeta.media_path || clip.media_path ? { media_path: prevMeta.media_path || clip.media_path, source_start: splitSourceStart } : {}),
            };
            const finalContent = writeSidecar(`${lines.join('\n').trimEnd()}\n${newBlock}`, 'wire', nodes);
            await applyPageSource(session, item, finalContent);
            host.toast?.(`Split "${baseCaption}" at ${fmtSec(splitLocal)}s.`, 'success');
        });

        const reorderClips = (boardId, orderedKeys) => enqueueSave(async () => {
            const item = boardById(boardId);
            if (!item) return;
            const sidecar = readSidecar(item.content || '', 'wire');
            const nodes = { ...(sidecar.nodes || {}) };
            orderedKeys.forEach((k, idx) => {
                if (k) nodes[k] = { ...(nodes[k] || {}), order: idx };
            });
            const finalContent = writeSidecar(sidecar.body, 'wire', nodes);
            await applyPageSource(session, item, finalContent);
        });

        const boardIdForTime = (t) => {
            for (const b of shotBoardsList) {
                const sp = boardSpanById.get(String(b.id));
                if (sp && t >= sp.start - 1e-6 && t < sp.end + 1e-6) return b.id;
            }
            return primaryBoard?.id ?? shotBoardsList[0]?.id ?? null;
        };

        const saveMarkers = (nextMarkers) => enqueueSave(async () => {
            const grouped = new Map(shotBoardsList.map((b) => [String(b.id), []]));
            for (const m of nextMarkers) {
                const ownerId = m._boardId != null && grouped.has(String(m._boardId)) ? m._boardId : boardIdForTime(m.time || 0);
                if (ownerId == null) continue;
                const bOff = liveOffsetForBoard(ownerId);
                const { _boardId, _boardOffset, ...rest } = m;
                grouped.get(String(ownerId)).push({ ...rest, time: Math.max(0, Math.round(((Number(m.time) || 0) - bOff) * 100) / 100) });
            }
            for (const board of shotBoardsList) {
                const nextList = grouped.get(String(board.id)) || [];
                const prevList = readBoardMarkers(board.content || '');
                if (JSON.stringify(nextList) === JSON.stringify(prevList)) continue;
                await applyPageSource(session, board, setBoardMarkers(board.content || '', nextList), null, { render: false });
            }
        });

        const saveLayers = (nextLayers) => enqueueSave(async () => {
            const grouped = new Map(shotBoardsList.map((b) => [String(b.id), []]));
            for (const layer of nextLayers) {
                const ownerId = layer._boardId != null && grouped.has(String(layer._boardId)) ? layer._boardId : boardIdForTime(layer.start || 0);
                if (ownerId == null) continue;
                const bOff = liveOffsetForBoard(ownerId);
                const { _boardId, _boardOffset, ...rest } = layer;
                grouped.get(String(ownerId)).push({
                    ...rest,
                    start: Math.max(0, Math.round(((Number(layer.start) || 0) - bOff) * 1000) / 1000),
                });
            }
            for (const board of shotBoardsList) {
                const nextList = grouped.get(String(board.id)) || [];
                const prevList = readBoardLayers(board.content || '');
                if (JSON.stringify(nextList) === JSON.stringify(prevList)) continue;
                await applyPageSource(session, board, setBoardLayers(board.content || '', nextList), null, { render: false });
            }
        });

        const uploadAudioTrack = async (file) => {
            try {
                const form = new FormData();
                form.append('file', file);
                const uploaded = await api(path(session, '/attachments'), { method: 'POST', body: form });
                if (!uploaded?.id) return null;
                const nextAssets = { ...(session.planSetup?.assets || {}), audio: { asset_id: uploaded.id, name: uploaded.filename || file.name } };
                session.planSetup = await api(path(session, '/setup'), { method: 'PUT', body: { ...(session.planSetup || {}), assets: nextAssets } });
                host.toast?.(`Attached audio track "${file.name}".`, 'success');
                return { url: `/api${path(session, `/attachments/${encodeURIComponent(uploaded.id)}`)}`, name: uploaded.filename || file.name };
            } catch (err) {
                host.toast?.(err?.message || 'Could not upload audio file.', 'error');
                return null;
            }
        };

        const removeAudioTrack = async () => {
            try {
                const nextAssets = { ...(session.planSetup?.assets || {}) };
                delete nextAssets.audio;
                session.planSetup = await api(path(session, '/setup'), { method: 'PUT', body: { ...(session.planSetup || {}), assets: nextAssets } });
                host.toast?.('Removed audio track.', 'success');
                return true;
            } catch (err) {
                host.toast?.(err?.message || 'Could not remove audio track.', 'error');
                return false;
            }
        };

        const resolveMediaUrl = (relPath) => `/api${path(session, `/media-files/${String(relPath || '').replace(/^\/+/, '').split('/').filter(Boolean).map(encodeURIComponent).join('/')}`)}`;

        const uploadProjectMedia = async (file, category = 'assets') => {
            const form = new FormData();
            form.append('file', file);
            const uploaded = await api(path(session, `/media-files/upload?category=${encodeURIComponent(category)}`), { method: 'POST', body: form });
            try {
                const mediaRes = await api(path(session, '/media-files'));
                if (alive && mediaRes) tl.setProjectMedia(mediaRes);
            } catch {}
            return uploaded;
        };

        const createHyperframeComp = async (spec) => {
            const created = await api(path(session, '/hyperframes'), { method: 'POST', body: spec });
            try {
                const mediaRes = await api(path(session, '/media-files'));
                if (alive && mediaRes) tl.setProjectMedia(mediaRes);
            } catch {}
            return created;
        };

        let exportTimer = null;
        let exportPill = null;
        let ticketLaneSelect = null;
        const clearExportUi = () => {
            if (exportTimer) { clearTimeout(exportTimer); exportTimer = null; }
            exportPill?.remove();
            exportPill = null;
        };
        const renderExportPill = ({ jobId = '', percent = 0, message = 'Preparing...', status = 'running', downloadUrl = '', captionsUrl = '', filename = 'storyboard.mp4' }) => {
            if (!alive) return;
            if (!exportPill) {
                exportPill = document.createElement('div');
                exportPill.className = 'shot-tl-export-pill';
                exportPill.setAttribute('role', 'status');
                preview.append(exportPill);
            }
            const pct = Math.max(0, Math.min(100, Math.round(Number(percent) || 0)));
            if ((status === 'completed' || status === 'done') && downloadUrl) {
                exportPill.innerHTML = `<span class="shot-tl-export-msg">Exported ${esc(filename)}</span><a class="header-button primary" href="${esc(downloadUrl)}" download="${esc(filename)}">Download MP4</a>${captionsUrl ? `<a class="header-button" href="${esc(captionsUrl)}" download>Captions</a>` : ''}<button type="button" class="header-button" data-exp-close>Close</button>`;
                exportPill.querySelector('[data-exp-close]')?.addEventListener('click', clearExportUi);
                return;
            }
            if (status === 'failed' || status === 'error' || status === 'cancelled') {
                exportPill.innerHTML = `<span class="shot-tl-export-msg">${esc(message || (status === 'cancelled' ? 'Export cancelled.' : 'Export failed.'))}</span><button type="button" class="header-button" data-exp-close>Close</button>`;
                exportPill.querySelector('[data-exp-close]')?.addEventListener('click', clearExportUi);
                return;
            }
            exportPill.innerHTML = `<span class="shot-tl-export-msg">Exporting MP4 (${pct}%): ${esc(message || 'Rendering...')}</span><span class="shot-tl-export-bar"><span style="width:${pct}%"></span></span>${jobId ? '<button type="button" class="header-button" data-exp-cancel>Cancel</button>' : ''}`;
            exportPill.querySelector('[data-exp-cancel]')?.addEventListener('click', async (ev) => {
                ev.currentTarget.disabled = true;
                try {
                    const cRes = await api(path(session, `/export-mp4/jobs/${encodeURIComponent(jobId)}/cancel`), { method: 'POST' });
                    if (exportTimer) { clearTimeout(exportTimer); exportTimer = null; }
                    renderExportPill({ jobId, status: cRes?.status || 'cancelled', message: cRes?.message || 'Cancelled export.' });
                } catch (err) {
                    host.toast?.(err?.message || 'Could not cancel export.', 'error');
                }
            });
        };

        const exportTimelineMp4 = async (payload) => {
            clearExportUi();
            renderExportPill({ percent: 2, message: 'Queueing MP4 export...', status: 'running' });
            try {
                const startRes = await api(path(session, '/export-mp4/jobs'), {
                    method: 'POST',
                    body: {
                        board_id: primaryBoard?.id || null,
                        board_name: primaryBoard?.title || session.board?.name || 'storyboard',
                        audio_asset_id: session.planSetup?.assets?.audio?.asset_id || null,
                        ...payload,
                    },
                });
                const jobId = startRes?.job_id;
                if (!jobId) throw new Error('Server did not return an export job ID.');
                renderExportPill({ jobId, percent: startRes.percent ?? 5, message: startRes.message || 'Starting...', status: startRes.status || 'running' });
                const poll = async () => {
                    if (!alive) return;
                    try {
                        const job = await api(path(session, `/export-mp4/jobs/${encodeURIComponent(jobId)}`));
                        if (!alive) return;
                        if (job?.status === 'completed' || job?.status === 'done') {
                            exportTimer = null;
                            const dlUrl = job.download_url || '';
                            const fname = job.filename || 'storyboard.mp4';
                            renderExportPill({ jobId, percent: 100, status: 'completed', downloadUrl: dlUrl, captionsUrl: job.captions_url, filename: fname });
                            if (dlUrl) {
                                const a = document.createElement('a');
                                a.href = dlUrl;
                                a.download = fname;
                                document.body.append(a);
                                a.click();
                                a.remove();
                            }
                            host.toast?.(`Exported ${fname}.`, 'success');
                            return;
                        }
                        if (job?.status === 'failed' || job?.status === 'error' || job?.status === 'cancelled') {
                            exportTimer = null;
                            renderExportPill({ jobId, status: job.status, message: job.error || job.message });
                            if (job.status === 'failed' || job.status === 'error') host.toast?.(job.error || 'Could not export MP4.', 'error');
                            return;
                        }
                        renderExportPill({ jobId, percent: job?.percent ?? 10, message: job?.message || 'Encoding...', status: 'running' });
                        exportTimer = setTimeout(poll, 800);
                    } catch (err) {
                        if (!alive) return;
                        exportTimer = null;
                        renderExportPill({ jobId, status: 'error', message: err?.message || 'Lost export job status.' });
                    }
                };
                exportTimer = setTimeout(poll, 800);
            } catch (err) {
                renderExportPill({ status: 'error', message: err?.message || 'Could not export MP4.' });
                host.toast?.(err?.message || 'Could not export MP4.', 'error');
            }
        };

        const tlKey = shotBoardsList.map((b) => b.id).join(',');
        const heldClip = session.studioContext?.surface === 'timeline_clip' ? session.studioContext.fields : null;
        const heldIndex = heldClip ? shots.findIndex((shot) => String(shot.board) === String(heldClip.board_id) && shot.node?.key === heldClip.item_id) : -1;
        const initialTimelineTime = session.lastTimelineTime?.key === tlKey ? session.lastTimelineTime.time : null;
        const tl = createShotTimeline(preview, {
            shots,
            initialIndex: heldIndex >= 0 ? heldIndex : null,
            initialTime: initialTimelineTime,
            targetDuration,
            markers,
            layers,
            scenes,
            audio,
            resolveMediaUrl,
            resolveWaveformUrl: (relPath) => `/api${path(session, `/media-waveform?path=${encodeURIComponent(relPath)}`)}`,
            onUploadMedia: uploadProjectMedia,
            onMediaAdded: (layer) => host.toast?.(`Added ${layer?.name || 'media'} to the timeline.`, 'success'),
            onCreateHyperframe: createHyperframeComp,
            onRenderBlender3d: (spec) => api(path(session, '/blender-3d-layers/render'), { method: 'POST', body: spec }),
            onExportMp4: exportTimelineMp4,
            onPreviewEdit: body => api(path(session, '/cutroom-preview'), {
                method: 'POST', body: body?.kind === 'voice' ? body : { ...body, provider: session.provider, model: session.model },
            }),
            onApplyEdit: saveLayers,
            onAiSuggestLayers: ({ addLayers }) => openAiLayerSuggestDrawer({
                opener: document.activeElement,
                onGenerate: ({ instruction, use_ai = true }) => {
                    const liveLayers = tl.getState?.()?.layers || layers;
                    const capLayer = liveLayers.find((l) => l.kind === 'captions' && l.media_path);
                    return api(path(session, '/ai-suggest-layers'), {
                        method: 'POST',
                        body: {
                            vtt_path: capLayer?.media_path || '',
                            instruction,
                            duration_s: tl.total,
                            accent_color: session.planSetup?.brand_kit?.accent_color || '#f97316',
                            use_ai: Boolean(use_ai),
                        },
                    });
                },
                onApplyLayers: async (picked) => {
                    addLayers(picked);
                    host.toast?.(`Added ${picked.length} AI-suggested layer(s).`, 'success');
                },
            }),
            onContinuityQa: () => openContinuityQaDrawer({
                opener: document.activeElement,
                onRunQa: ({ use_ai }) => {
                    const qaChapters = shotBoardsList.map((b) => {
                        const bClips = tl.clips.filter((c) => String(c.board) === String(b.id));
                        const firstClip = bClips[0];
                        const bLayers = readBoardLayers(b.content || '');
                        const cap = bLayers.find((l) => l.kind === 'captions' && l.media_path);
                        return {
                            board_id: b.id,
                            title: b.title,
                            media_path: firstClip?.media_path || '',
                            source_start: Number(firstClip?.source_start || 0),
                            duration_s: bClips.reduce((acc, c) => acc + (Number(c.duration) || 0), 0) || readBoardDuration(b.content || '') || 0,
                            vtt_path: cap?.media_path || '',
                        };
                    }).filter((c) => c.media_path);
                    return api(path(session, '/continuity-qa'), { method: 'POST', body: { chapters: qaChapters, use_ai } });
                },
                onJumpTime: (t) => tl.seekTo(t),
            }),
            onBrandKit: async () => {
                let initialKit = session.planSetup?.brand_kit || {};
                try {
                    const r = await api(path(session, '/brand-kit'));
                    if (r?.brand_kit) initialKit = r.brand_kit;
                } catch {}
                if (!alive) return;
                openBrandKitDrawer({
                    opener: document.activeElement,
                    initialKit,
                    initialProductionMode: resolveProdMode(),
                    onSave: async (kit) => {
                        if (kit.production_mode) {
                            const mr = await api(path(session, '/production-mode'), { method: 'PUT', body: { production_mode: kit.production_mode } });
                            if (!session.planSetup) session.planSetup = {};
                            session.planSetup.production_mode = mr?.production_mode || kit.production_mode;
                            previzButton.hidden = session.planSetup.production_mode === 'presentation';
                        }
                        const r = await api(path(session, '/brand-kit'), { method: 'PUT', body: kit });
                        if (session.planSetup) session.planSetup.brand_kit = r?.brand_kit || kit;
                        host.toast?.('Saved Brand Kit defaults.', 'success');
                    },
                    onApplyAll: async (kit) => {
                        if (kit.production_mode) {
                            const mr = await api(path(session, '/production-mode'), { method: 'PUT', body: { production_mode: kit.production_mode } });
                            if (!session.planSetup) session.planSetup = {};
                            session.planSetup.production_mode = mr?.production_mode || kit.production_mode;
                            previzButton.hidden = session.planSetup.production_mode === 'presentation';
                        }
                        const r = await api(path(session, '/brand-kit/apply-all'), { method: 'POST', body: kit });
                        if (session.planSetup) session.planSetup.brand_kit = r?.brand_kit || kit;
                        host.toast?.(`Applied Brand Kit across ${r?.updated_hyperframes ?? 0} HyperFrames and ${r?.updated_boards ?? 0} storyboards.`, 'success');
                        await load(session);
                    },
                });
            },
            onUpdateClips: (edits) => { saveBatchTimings(edits).catch((e) => host.toast?.(e?.message || 'Could not save timing.', 'error')); },
            onSplitClip: (clip, splitLocal) => { splitClip(clip, splitLocal).catch((e) => host.toast?.(e?.message || 'Could not split shot.', 'error')); },
            onReorderClips: (bId, keys) => { reorderClips(bId, keys).catch((e) => host.toast?.(e?.message || 'Could not reorder shots.', 'error')); },
            onMarkersChange: (m) => { saveMarkers(m).catch((e) => host.toast?.(e?.message || 'Could not save markers.', 'error')); },
            onLayersChange: (l) => { saveLayers(l).catch((e) => host.toast?.(e?.message || 'Could not save layers.', 'error')); },
            onUploadAudio: uploadAudioTrack,
            onRemoveAudio: removeAudioTrack,
            onShownClip: (clips, index, edit) => showShotNotes(session, clips.map(c => c.node), index, clips[index], edit),
            onSelectClip: (clip, index, { auto = false } = {}) => {
                if (auto && session.studioContext?.surface !== 'timeline_clip') return;
                setStudioContext(session, 'timeline_clip', timelineClipFields(clip, index), () => tl.el.isConnected);
            },
            onAskLayer: (layer) => {
                const input = document.getElementById('plan-composer-input')
                    || document.querySelector('.plan-composer textarea, .plan-composer input, #plan-prompt, [data-plan-composer-input]');
                if (!input) return;
                const name = layer.name || layer.kind || 'object';
                if (!String(input.value || '').trim()) input.value = `Update the ${name}: `;
                input.focus();
            },
            onShotJoin: (clip) => enqueueSave(async () => {
                const item = boardById(clip.board);
                const key = clip.node?.screenKey || clip.node?.key;
                if (!item || !key) return;
                const patch = {
                    fade_in: Number(clip.fade_in) || 0,
                    fade_out: Number(clip.fade_out) || 0,
                    join: clip.join || 'cut',
                };
                await applyPageSource(session, item, updateNodeMeta(item.content || '', 'wire', { key, patch }).content, null, { render: false });
            }).catch((e) => host.toast?.(e?.message || 'Could not save the shot fade.', 'error')),
            onSelectLayer: (layer, info) => {
                const isStep = Boolean(info?.step);
                setStudioContext(session, isStep ? 'timeline_step' : 'timeline_layer', {
                    board_id: layer._boardId ?? primaryBoard?.id ?? null,
                    item_id: layer.id,
                    layer_id: layer.id,
                    kind: layer.kind,
                    title: isStep ? `Step ${info.stepIndex + 1}: ${info.step[1]}` : (layer.name || layer.kind || 'Layer'),
                    step_index: info?.stepIndex ?? null,
                    time_s: Math.round(((info?.time ?? layer.start) || 0) * 100) / 100,
                }, () => tl.el.isConnected);
            },
            // Generative audio clips (kind 'audio' layers): same-origin URLs, generated audio keys, media_path, or workspace attachments.
            resolveAudioUrl: (layer) => {
                if (layer.screen_key) return `/api${path(session, `/generative-audio/${encodeURIComponent(layer.screen_key)}`)}`;
                if (layer.asset_id) return `/api${path(session, `/attachments/${encodeURIComponent(layer.asset_id)}`)}`;
                if (layer.media_path) return resolveMediaUrl(layer.media_path);
                const url = String(layer.url || '');
                return /^\/(?!\/)/.test(url) || url.startsWith('blob:') ? url : '';
            },
            onSelectAudioClip: (layer, span) => setStudioContext(session, 'timeline_audio', {
                board_id: primaryBoard?.id ?? null, item_id: layer.id, title: layer.name || 'Generative audio', kind: 'audio',
                source_node: layer.node || null, start_s: span.start_s, end_s: span.end_s,
            }, () => tl.el.isConnected),
            onOpenShot: (clip, index, opener) => {
                const board = boardById(clip.board);
                if (!board) return;
                const nodes = shots.filter((shot) => shot.board === clip.board).map((shot) => shot.node);
                openShotModal(session, board, clip.node, null, { nodes }, opener)
                    .catch((error) => host.toast?.(error?.message || 'Could not open the shot.', 'error'));
            },
        });
        const reviewBtn = document.createElement('button');
        reviewBtn.type = 'button';
        reviewBtn.textContent = 'Preview edit';
        reviewBtn.title = 'Review a change to the current guide using the chat draft or selected note';
        reviewBtn.className = 'header-button';
        reviewBtn.onclick = () => {
            const note = root.querySelector('#story-notes:not([hidden]) [data-story-shot] p');
            const selection = window.getSelection();
            const instruction = note ? (note.contains(selection.anchorNode) && selection.toString() || note.textContent) : session.draft;
            Promise.resolve().then(() => tl.reviewCurrent(instruction)).catch(e => host.toast?.(e.message, 'error'));
        };
        if (layers.some(l => l.steps || l.kind === 'captions' || l.kind === 'card' || (l.kind === 'audio' && Array.isArray(l.lines) && l.lines.length))) (previzButton.hidden ? renderButton : previzButton).before(reviewBtn);
        if (heldIndex >= 0) setStudioContext(session, 'timeline_clip', timelineClipFields(tl.clips[heldIndex], heldIndex), () => tl.el.isConnected, { restore: true });
        queueMicrotask(() => paintStudioContext(session));
        session.activeTimeline = tl;
        let alive = true;
        session.previewCleanup = () => {
            alive = false;
            const st = tl.getState?.();
            if (st && Number.isFinite(st.time)) session.lastTimelineTime = { key: tlKey, time: st.time };
            if (session.activeTimeline === tl) session.activeTimeline = null;
            clearExportUi();
            ticketLaneSelect?.remove();
            ticketLaneSelect = null;
            reviewBtn.remove();
            previzButton.remove();
            renderButton.remove();
            tl.destroy();
            preview.classList.remove('plan-timeline-host');
        };
        if (shotBoardsList.length === 1 && primaryBoard) {
            api(path(session, '/storyboard-tickets')).then((tRes) => {
                if (!alive) return;
                const lanes = Array.isArray(tRes?.lanes) ? tRes.lanes : [];
                const targetUrl = `#plan-storyboard:${session.id}:${primaryBoard.id}`;
                const matched = (tRes?.items || []).find((it) => it.source_url === targetUrl || Number(it.source_external_id) === Number(primaryBoard.id));
                const navLeft = root.querySelector('.plan-cutroom-nav-left');
                if (!matched || !lanes.length || !navLeft) return;
                ticketLaneSelect = document.createElement('select');
                ticketLaneSelect.className = 'plan-cutroom-ticket-lane';
                ticketLaneSelect.setAttribute('aria-label', 'Ticket status');
                ticketLaneSelect.title = matched.title ? `Kanban status: ${matched.title}` : 'Kanban ticket status';
                ticketLaneSelect.innerHTML = lanes.map((ln) => `<option value="${ln.id}"${Number(ln.id) === Number(matched.lane_id) ? ' selected' : ''}>${esc(ln.name)}</option>`).join('');
                ticketLaneSelect.addEventListener('change', async () => {
                    const nextLane = Number(ticketLaneSelect.value);
                    ticketLaneSelect.disabled = true;
                    try {
                        const moved = await api(path(session, `/storyboards/${primaryBoard.id}/ticket-lane`), {
                            method: 'PUT',
                            body: { lane_id: nextLane },
                        });
                        host.toast?.(`Moved ticket to ${moved?.lane_name || 'selected lane'}.`, 'success');
                    } catch (err) {
                        host.toast?.(err?.message || 'Could not update ticket status.', 'error');
                    } finally {
                        if (ticketLaneSelect) ticketLaneSelect.disabled = false;
                    }
                });
                navLeft.append(ticketLaneSelect);
            }).catch(() => {});
        }
        const previzEndpoint = primaryBoard ? path(session, `/blender-previz/${primaryBoard.id}`) : '';
        const previzMediaUrl = (ver, kind = 'video', tag = '') => (
            `/api${previzEndpoint}/${encodeURIComponent(ver)}/media/${kind}${tag ? `?t=${encodeURIComponent(tag)}` : ''}`
        );
        const refreshTimelineFrames = async () => {
            let status = null;
            try { status = await api(path(session, '/interface-shots')); } catch { status = null; }
            if (!alive || !status) return;
            const stillsByClip = tl.clips.map((clip) => {
                const start = matchSavedShot(status, clip.node);
                const names = [start, clip.mid_frame, clip.end_frame]
                    .filter((name) => name && (name === start || status.shots?.[name]));
                return names.filter((name, index) => name !== names[index - 1]).map((name) => {
                    const src = `/api${path(session, `/interface-shots/${encodeURIComponent(name)}`)}${status.shots?.[name]?.captured_at ? `?t=${encodeURIComponent(status.shots[name].captured_at)}` : ''}`;
                    return { src, thumb: status.shots?.[name]?.thumb || `/api${path(session, `/interface-shots/${encodeURIComponent(name)}`)}?thumb=1` };
                });
            });
            tl.setFrames(stillsByClip);
        };
        previzButton.onclick = async () => {
            if (!primaryBoard) return;
            previzButton.disabled = true;
            try {
                const state = await api(previzEndpoint);
                if (!alive) return;
                const clips = tl.clips.filter((clip) => String(clip.board) === String(primaryBoard.id));
                const last = clips.at(-1);
                const duration = targetDuration || (last ? last.end - last.boardOffset : 5);
                const previzShots = clips.map((clip) => ({
                    shot_key: clip.node?.screenKey || clip.node?.key || '',
                    caption: clip.caption,
                    start_s: Number((clip.start - clip.boardOffset).toFixed(3)),
                    end_s: Number((clip.end - clip.boardOffset).toFixed(3)),
                    note: clip.note || '',
                    ref_keys: [clip.mid_frame, clip.end_frame, ...(clip.refs || [])].filter(Boolean),
                }));
                openBlenderPreviz({
                    opener: previzButton,
                    title: primaryBoard.title,
                    boardId: primaryBoard.id,
                    duration,
                    shots: previzShots,
                    boardContext: session.planSetup?.notes || '',
                    initialState: state,
                    api,
                    endpointBase: previzEndpoint,
                    toast: host.toast,
                    onPrevizReady: (created, vidUrl) => {
                        if (!alive) return;
                        tl.setPrevizVideo({ url: vidUrl || previzMediaUrl(created.version, 'video', created.created_at), version: created.version }, { switchToPreviz: true });
                    },
                    onKeyframesExported: refreshTimelineFrames,
                });
            } catch (error) {
                host.toast?.(error?.message || 'Could not load Blender previz.', 'error');
            } finally {
                previzButton.disabled = false;
            }
        };
        const openAiVideoRender = async () => {
            renderButton.disabled = true;
            try {
                const endpoint = path(session, `/final-render/${primaryBoard.id}`);
                const [catalog, pictures, setup, bible, previous, previzState] = await Promise.all([
                    api(path(session, '/generative-models')), api(path(session, '/interface-shots')),
                    api(path(session, '/setup')), api(path(session, '/film-bible')).catch(() => null),
                    api(endpoint),
                    previzEndpoint ? api(previzEndpoint).catch(() => null) : Promise.resolve(null),
                ]);
                if (!alive) return;
                const clips = tl.clips.filter((clip) => String(clip.board) === String(primaryBoard.id));
                const last = clips.at(-1);
                const duration = targetDuration || last.end - last.boardOffset;
                const candidates = new Map();
                const boardShots = clips.map((clip) => {
                    const frames = [['Start', matchSavedShot(pictures, clip.node)], ['Middle', clip.mid_frame], ['End', clip.end_frame]];
                    for (const [role, key] of frames) {
                        if (key && !candidates.has(key) && pictures.shots?.[key]) {
                            candidates.set(key, { key, label: `${clip.caption} · ${role}`, thumb: pictures.shots[key].thumb });
                        }
                    }
                    return {
                        ...clip, frames: frames.filter(([, key]) => candidates.has(key)),
                        before: (clip.start - clip.boardOffset).toFixed(3), after: (clip.end - clip.boardOffset).toFixed(3),
                    };
                });
                const extraImages = [
                    ...Object.entries(setup.assets || {}).map(([slot, asset]) => [asset.screen_key, asset.name || slot]),
                    ...boardShots.flatMap((shot) => shot.refs.filter((id) => id.startsWith('image:')).map((id) => [id.slice(6), shot.caption])),
                    ...parseReferences(bible?.content || '').map((ref) => [ref.target.match(/\/interface-shots\/([\w-]+)/)?.[1], ref.name]),
                ];
                for (const [key, name] of extraImages) {
                    if (key && !candidates.has(key) && pictures.shots?.[key]) {
                        candidates.set(key, { key, label: `Reference · ${name}`, thumb: pictures.shots[key].thumb });
                    }
                }
                const graphPrompts = genBoards(session).flatMap((board) => {
                    const graph = readGraph(board.content);
                    const linked = new Set(graph.nodes.filter((node) => node.kind === 'video'
                        && (node.shot_inputs || []).some((entry) => Number(entry.board) === Number(primaryBoard.id))).map((node) => node.id));
                    const promptIds = new Set(graph.wires.filter((wire) => linked.has(wire.to)).map((wire) => wire.from));
                    return graph.nodes.filter((node) => node.kind === 'prompt' && promptIds.has(node.id)).map((node) => node.text);
                });
                const closingAt = Math.round((last.end - last.boardOffset - last.duration * (last.end_hold ?? DEFAULT_END_HOLD)) * 1000) / 1000;
                const closing = candidates.has(last.end_frame) && closingAt > 0 && closingAt < duration
                    ? { key: last.end_frame, at: closingAt } : null;
                const soundtrack = setup.assets?.audio;
                const context = [
                    `Create one continuous ${duration.toFixed(3)}-second storyboard video in 16:9. Use normal speed. Match the approved visual continuity, shot actions and timing below. Timing ranges are the current edit; source frame numbers are cue references.`,
                    soundtrack ? 'Use the beat timing below. The original soundtrack will be added after generation.' : '',
                    closing ? 'The approved closing image will be added during final assembly. Leave generated picture free of lettering where the story calls for a clean plate.' : '',
                    setup.notes, bible?.content?.split(/^##\s+References\b/im)[0].trim(), ...(new Set(graphPrompts)),
                    Object.entries(setup.assets || {}).map(([slot, asset]) => `${slot}: ${asset.name || asset.screen_key || ''}`).join('\n'),
                    boardShots.map((clip) => [
                        `${clip.before} to ${clip.after}s · ${clip.caption}`, clip.note,
                        clip.frames.map(([role, key]) => `${role} image: ${key}`).join('; '),
                        clip.refs.length ? `Linked references: ${clip.refs.join(', ')}` : '',
                        clip.end_hold != null ? `Final image hold: ${Math.round(clip.end_hold * 100)}%` : '',
                    ].filter(Boolean).join('\n')).join('\n\n'),
                    markers.length ? `Beat markers\n${markers.map((marker) => `${marker.time}s · ${marker.title}`).join('\n')}` : '',
                    layers.filter((l) => l.kind !== 'audio').length ? `Overlay direction\n${layers.filter((l) => l.kind !== 'audio').map((layer) => `${layer.start}s for ${layer.duration}s · ${layer.text || layer.name}`).join('\n')}` : '',
                    previzState?.latest?.camera_map_context ? `Approved Blender camera & motion map (${previzState.latest.version})\n${previzState.latest.camera_map_context}` : '',
                ].filter(Boolean).join('\n\n');
                const audioLayerCount = layers.filter((l) => l.kind === 'audio').length;
                const firstRefs = boardShots[0].frames;
                const first = firstRefs.find(([role]) => role === 'End')?.[1] || firstRefs[0]?.[1];
                const lastRefs = boardShots.at(-1).frames;
                const finish = lastRefs.find(([role]) => role === (closing ? 'Start' : 'End'))?.[1] || lastRefs.at(-1)?.[1];
                const finalShots = boardShots.map((clip) => ({
                    shot_key: clip.node?.screenKey || clip.node?.key || '',
                    caption: clip.caption,
                    start_s: Number(clip.before),
                    end_s: Number(clip.after),
                    note: clip.note || '',
                    start_frame: matchSavedShot(pictures, clip.node) || null,
                    mid_frame: clip.mid_frame || null,
                    end_frame: clip.end_frame || null,
                    refs: clip.refs || [],
                }));
                const textLayerCount = layers.filter((l) => l.kind !== 'audio' && String(l.text || l.name || '').trim()).length;
                const openRenderDrawerWithRange = (initialPatchRange = null) => openFinalRender({
                    opener: renderButton, title: primaryBoard.title, models: catalog.models || [], duration,
                    shots: finalShots, context,
                    candidates: [...candidates.values()], defaultRefs: [...new Set([first, finish].filter(Boolean))],
                    audio: soundtrack?.name, audioLayerCount, textLayerCount, closing,
                    latest: previous.render, versions: previous.versions || [], director: previous.director || null,
                    api, endpointBase: endpoint, toast: host.toast,
                    initialPatchRange,
                    submit: (body) => api(endpoint, { method: 'POST', body }),
                    videoUrl: (key) => `/api${path(session, `/generative-video/${encodeURIComponent(key)}`)}`,
                    onFinalReady: (job) => {
                        if (!alive || !job) return;
                        const ver = job.version;
                        const href = ver && /^v\d{3}$/.test(String(ver))
                            ? `/api${endpoint}/jobs/${encodeURIComponent(ver)}/media?t=${encodeURIComponent(job.completed_at || job.created_at || Date.now())}`
                            : (job.screen_key ? `/api${path(session, `/generative-video/${encodeURIComponent(job.screen_key)}`)}` : '');
                        if (href) tl.setFinalVideo({ url: href, version: ver || job.screen_key });
                        if (Array.isArray(job.qa_pins)) {
                            tl.setQaPins(job.qa_pins, { onPinClick: (pin) => openRenderDrawerWithRange(pin.suggested_patch || null) });
                        }
                    },
                    onPromoted: () => {
                        if (alive) refreshTimelineFrames();
                    },
                });
                openRenderDrawerWithRange(null);
            } catch (error) {
                host.toast?.(error?.message || 'Could not load the final render.', 'error');
            } finally {
                renderButton.disabled = false;
            }
        };
        let activeDrawerJobId = null;
        const cancelActiveDrawerJob = async () => {
            if (!activeDrawerJobId) return;
            const jid = activeDrawerJobId;
            activeDrawerJobId = null;
            await api(path(session, `/export-mp4/jobs/${encodeURIComponent(jid)}/cancel`), { method: 'POST' }).catch(() => {});
        };
        const runExportJobAsync = async ({ width, height, fps, burn_captions, scope, onProgress }) => {
            const basePayload = tl.getExportPayload ? tl.getExportPayload() : {};
            const startRes = await api(path(session, '/export-mp4/jobs'), {
                method: 'POST',
                body: {
                    ...basePayload,
                    width: width || basePayload.width || 1280,
                    height: height || basePayload.height || 720,
                    fps: fps || basePayload.fps || 25,
                    burn_captions: Boolean(burn_captions),
                    scope: scope || 'current',
                    audio_asset_id: session.planSetup?.assets?.audio?.asset_id || null,
                    board_id: primaryBoard?.id || null,
                    board_name: primaryBoard?.title || session.board?.name || 'storyboard',
                },
            });
            const jobId = startRes?.job_id;
            if (!jobId) throw new Error('Server did not return an export job ID.');
            activeDrawerJobId = jobId;
            onProgress?.(startRes.percent ?? 10, startRes.message || 'Starting render...');
            try {
                while (alive) {
                    await new Promise((r) => setTimeout(r, 750));
                    if (!alive) break;
                    const job = await api(path(session, `/export-mp4/jobs/${encodeURIComponent(jobId)}`));
                    if (job?.status === 'completed' || job?.status === 'done') {
                        return { url: job.download_url, vtt_url: job.captions_url, filename: job.filename || 'program.mp4' };
                    }
                    if (job?.status === 'failed' || job?.status === 'error' || job?.status === 'cancelled') {
                        throw new Error(job?.error || job?.message || 'Export failed.');
                    }
                    onProgress?.(job?.percent ?? 15, job?.message || 'Encoding...');
                }
            } finally {
                if (activeDrawerJobId === jobId) activeDrawerJobId = null;
            }
            return null;
        };
        renderButton.onclick = async () => {
            const mode = resolveProdMode();
            renderButton.disabled = true;
            try {
                const pf = await api(path(session, '/preflight')).catch(() => session.cutroomPreflight || null);
                if (!alive) return;
                if (pf) session.cutroomPreflight = pf;
                const liveState = tl.getState?.();
                const liveLayers = liveState?.layers || layers;
                openProgramRenderDrawer({
                    opener: renderButton,
                    title: primaryBoard?.title || session.board?.name || 'Cutroom',
                    productionMode: mode,
                    totalDuration: tl.total,
                    currentDuration: tl.total,
                    clipsCount: (liveState?.clips || tl.clips || []).length,
                    chaptersCount: shotBoardsList.length,
                    hasBlender3d: liveLayers.some((l) => l.kind === 'blender_3d'),
                    preflight: pf,
                    onChangeProductionMode: async (nextMode) => {
                        const r = await api(path(session, '/production-mode'), { method: 'PUT', body: { production_mode: nextMode } });
                        if (!session.planSetup) session.planSetup = {};
                        session.planSetup.production_mode = r?.production_mode || nextMode;
                        previzButton.hidden = session.planSetup.production_mode === 'presentation';
                    },
                    onRunExport: runExportJobAsync,
                    onCancelExport: cancelActiveDrawerJob,
                    onJumpTime: (t) => tl.seekTo(t),
                    onOpenAiRender: primaryBoard ? openAiVideoRender : null,
                    toast: host.toast,
                });
            } catch (error) {
                host.toast?.(error?.message || 'Could not open Program Render.', 'error');
            } finally {
                renderButton.disabled = false;
            }
        };
        (async () => {
            if (!session.planSetup) {
                try {
                    session.planSetup = await api(path(session, '/setup'));
                } catch {}
            }
            let mediaRes = null;
            let pfRes = null;
            try {
                [mediaRes, pfRes] = await Promise.all([
                    api(path(session, '/media-files')).catch(() => null),
                    api(path(session, '/preflight')).catch(() => null),
                ]);
                if (alive && pfRes) {
                    session.cutroomPreflight = pfRes;
                    previzButton.hidden = resolveProdMode() === 'presentation';
                }
                if (alive && (mediaRes || pfRes)) {
                    tl.setProjectMedia({
                        ...(mediaRes || { items: [], hyperframes: [] }),
                        blend_files: pfRes?.blend_files || [],
                    });
                }
            } catch {}
            const hasStemOrClipAudio = layers.some((l) => l.kind === 'audio') || shots.some((s) => Boolean(s.media_path));
            if (alive && !audio && session.planSetup?.assets?.audio?.asset_id) {
                const a = session.planSetup.assets.audio;
                tl.setAudio({ url: `/api${path(session, `/attachments/${encodeURIComponent(a.asset_id)}`)}`, name: a.name || 'Audio track' });
            } else if (alive && !audio && !hasStemOrClipAudio && mediaRes) {
                const firstAudio = (mediaRes?.items || []).find((m) => m.kind === 'audio');
                if (firstAudio?.url) tl.setAudio({ url: firstAudio.url, name: firstAudio.name });
            }
            await refreshTimelineFrames();
            if (alive && previzEndpoint) {
                try {
                    const previzState = await api(previzEndpoint);
                    const latest = previzState?.latest;
                    if (alive && latest?.version && latest?.has_video) {
                        tl.setPrevizVideo({ url: previzMediaUrl(latest.version, 'video', latest.created_at), version: latest.version });
                    }
                } catch {}
            }
            if (alive && primaryBoard) {
                const finalEndpoint = path(session, `/final-render/${primaryBoard.id}`);
                try {
                    const finalState = await api(finalEndpoint);
                    const render = finalState?.render;
                    if (alive && render) {
                        const ver = render.version;
                        const href = ver && render.has_video && /^v\d{3}$/.test(String(ver))
                            ? `/api${finalEndpoint}/jobs/${encodeURIComponent(ver)}/media?t=${encodeURIComponent(render.completed_at || render.created_at || '')}`
                            : (render.screen_key ? `/api${path(session, `/generative-video/${encodeURIComponent(render.screen_key)}`)}` : '');
                        if (href) tl.setFinalVideo({ url: href, version: ver || render.screen_key });
                        if (ver && /^v\d{3}$/.test(String(ver))) {
                            try {
                                const qaRes = await api(`${finalEndpoint}/jobs/${encodeURIComponent(ver)}/qa-pins`);
                                if (alive && Array.isArray(qaRes?.pins)) {
                                    tl.setQaPins(qaRes.pins, {
                                        onPinClick: (pin) => {
                                            host.toast?.(`${pin.message || 'QA pin'} - Open Render final -> Patch range (${(pin.suggested_patch || []).join('s-')}s)`, 'info');
                                        },
                                    });
                                }
                            } catch {}
                        }
                    }
                } catch {}
            }
        })();
    }
    async function loadIfaceShots(session, model, canvas, generation) {
        let status;
        const imageUrl = (screenKey) => `/api${path(session, `/interface-shots/${encodeURIComponent(screenKey)}`)}`;
        const shotBlobs = session.ifaceShotBlobs ||= {};
        const shotSrc = async (name) => {
            // The same-origin URL loads directly; blob: URLs are blocked by the page's img-src policy.
            return shotBlobs[name] || imageUrl(name);
        };
        const paintCardShot = (card, href, capturedAt) => {
            if (!card || !href) return;
            const existing = card.querySelector('img.iface-stencil-thumb');
            if (existing && (existing.getAttribute('src') === href || existing.dataset.shotSrc === href)) return;
            const img = document.createElement('img');
            img.className = 'iface-shot iface-stencil-thumb';
            img.alt = '';
            img.draggable = false;
            img.decoding = 'async';
            img.loading = 'eager';
            img.dataset.shotSrc = href;
            img.src = href;
            if (capturedAt) img.title = `Stencil captured ${capturedAt}`;
            const slot = card.querySelector('.iface-shot, .iface-mini-stencil, .iface-card-content');
            if (slot) slot.replaceWith(img);
            else card.querySelector('.iface-node-head')?.insertAdjacentElement('afterend', img);
        };
        let applyingShots = false;
        const applyCachedShots = async (status) => {
            if (applyingShots || !status) return 0;
            applyingShots = true;
            const preview = root.querySelector('#plan-preview');
            const live = preview?.querySelector('.iface-canvas') || (canvas.el.isConnected ? canvas.el : null);
            const shots = status.shots && typeof status.shots === 'object' ? status.shots : {};
            const captures = pageCaptureFor({ has_site_map: session.workspace?.has_site_map, interface_shots: shots });
            const pageLanes = new Set(['public', 'auth', 'app', 'frontend', 'backend']);
            const pages = model.nodes.filter((node) => pageLanes.has(node.lane) && node.kind !== 'endpoint');
            let applied = 0, skipped = 0, err = '';
            const writeDebug = (extra = '') => {
                const debug = `${applied} applied, ${skipped} unmatched, saved=${(status.saved || []).length}, live=${Boolean(live)}${err ? `, err=${err}` : ''}${extra}`;
                if (live) live.dataset.ifaceShotDebug = debug;
                if (preview) preview.dataset.ifaceShotDebug = debug;
            };
            const cardFor = (node, name) => (live || preview)?.querySelector(`[data-screen-key="${CSS.escape(node.screenKey || name)}"]`)
                || (live || preview)?.querySelector(`[data-screen-key="${CSS.escape(name)}"]`)
                || (live || preview)?.querySelector(`[data-node="${CSS.escape(node.key)}"]`);
            try {
                // Paint API URLs immediately. GET /interface-shots/{id} is a same-origin
                // image/png and does not need a token header, so <img src> works and the
                // browser can decode visible cards first. Waiting to blob-ify every PNG
                // first left cards as placeholders and stalled decode of 2880x1800 shots.
                for (const node of pages) {
                    const name = matchSavedShot(status, node);
                    if (!name) { skipped += 1; continue; }
                    const meta = shots[name];
                    if (node.pencil?.source === 'scene' || meta?.quarantined || meta?.identity?.valid === false) continue;
                    const href = (meta && meta.thumb) || `${imageUrl(name)}?thumb=1`;
                    const isShot = /^\/shot\//i.test(node.route || '') || /^shot_/i.test(node.screenId || name || '');
                    // Use the same route and freshness checks on refresh as on first paint.
                    if (!isShot && (!meta || meta.current === false ||
                        !captures?.pages[name] || !captureFor(captures, { route: node.route }, name))) continue;
                    if (canvas.el.isConnected) {
                        canvas.setShot(node.key, {
                            thumb: href,
                            image: href,
                            stencil: meta?.stencil || '',
                            captured_at: meta?.captured_at || '',
                            current: meta ? meta.current !== false : true,
                        });
                    }
                    // Only storyboard frames need a second paint outside the canvas.
                    if (isShot && href) {
                        const card = cardFor(node, name);
                        paintCardShot(card, href, meta?.captured_at || '');
                        card?.querySelector('img.iface-shot')?.classList.add('iface-shot-frame');
                        applied += 1;
                    } else if (canvas.el.isConnected) applied += 1;
                }
            } catch (error) {
                err = String(error && error.message || error);
            } finally {
                writeDebug();
                applyingShots = false;
            }
            return applied;
        };
        const watchPreviewShots = () => {
            const preview = root.querySelector('#plan-preview');
            if (!preview || preview.dataset.ifaceShotWatch === '1') return;
            preview.dataset.ifaceShotWatch = '1';
            const remountedCanvas = (mutations) => mutations.some((mutation) => {
                for (const node of mutation.addedNodes) {
                    if (node.nodeType !== 1) continue;
                    if (node.matches?.('.iface-canvas, .erd-wrap, .erd-body') || node.querySelector?.('.iface-canvas')) return true;
                }
                return false;
            });
            const obs = new MutationObserver((mutations) => {
                if (applyingShots || !session.ifaceShotStatus) return;
                if (remountedCanvas(mutations)) applyCachedShots(session.ifaceShotStatus);
            });
            obs.observe(preview, { childList: true, subtree: true });
        };
        watchPreviewShots();
        if (session.ifaceShotStatus) applyCachedShots(session.ifaceShotStatus);
        try { status = await api(path(session, '/interface-shots')); }
        catch { return; }
        session.ifaceShotStatus = status;
        await applyCachedShots(status);
        ensureIfaceLayout(session);
        if (session.ifaceLayoutLoaded) session.ifaceLayoutMounted = true;
        const isStoryboard = isStoryboardWorkspace(session, model);
        if (isStoryboard) {
            root.querySelectorAll('.iface-shot-eye').forEach((el) => el.remove());
            canvas.el.querySelectorAll('.iface-shot-eye').forEach((el) => el.remove());
            return;
        }
        const canFetch = Boolean(status.production_url || (status.terminals_up && (status.frontend_url || status.backend_url)));
        if (!canFetch) {
            const reason = status.reason || 'Images cannot be fetched because the terminals are down. If they were up, this could show the frontend and the backend.';
            mountShotEye(canvas, reason);
            return;
        }
        const pageLanes = new Set(['public', 'auth', 'app', 'frontend', 'backend']);
        const pages = model.nodes.filter((node) => pageLanes.has(node.lane) && node.kind !== 'endpoint');
        for (const node of pages) {
            if (session.ifaceShots !== generation || !canvas.el.isConnected) return;
            if (!node.screenKey || !concretePageRoute(node.route)) continue;
            const name = matchSavedShot(status, node);
            // Reload and Rebuild load cached images only. Recapture happens from "Rescan images".
            if (name || node.shot?.image) continue;
            try {
                const result = await api(path(session, '/interface-shots'), { method: 'POST', body: { screen_id: node.screenKey, route: node.route, lane: node.lane } });
                if (session.ifaceShots !== generation || !canvas.el.isConnected) return;
                if (result.image) canvas.setShot(node.key, {
                    image: result.image,
                    captured_at: result.captured_at || '',
                    current: result.current !== false,
                });
                else if (result.reason) canvas.setShot(node.key, { reason: result.reason });
            } catch { /* leave the card placeholder */ }
        }
    }

    return { mountShotTimeline, loadIfaceShots };
}
