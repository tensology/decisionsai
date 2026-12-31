import { reviewSelection } from './cutroom/selection.js?v=20261214-cutroom5';
// Storyboard timeline NLE: multi-track shot timeline with playback, frame scrubbing, drag-trim handles,
// magnetic snapping, ripple editing, split-at-playhead, clip reordering, beat markers, synced audio playback,
// and local FFmpeg MP4 export. Timing, zoom, ruler, snap, and marker maths come from Cut Room's MIT modules
// (./cutroom, MIT, (c) 2026 MartinDelophy).
import { formatClock } from './cutroom/timeline.js?v=20261207-timeline1';
import {
    TIMELINE_FRAME_RATE, TIMELINE_MIN_ZOOM, TIMELINE_MAX_ZOOM, clampTimelineZoom, getTimelineZoomForVisibleDuration, getTimelineInitialContentZoom,
    getTimelineProjectDuration, getTimelineRulerTicks, getTimelineTrackWidthPercent, getTimelineZoomLabel,
} from './cutroom/timelineScale.js?v=20261207-timeline1';
import { findClosestTimelineSnap, formatTimelineSnapTime } from './cutroom/timelineSnap.js?v=20261208-nle1';
import { normalizeTimelineMarkers } from './cutroom/timelineMarkers.js?v=20261208-nle1';
import { IMAGE_SEGMENT_SECONDS } from './cutroom/editor-config.js?v=20261207-timeline1';
import { openLayerEditor, openLayerMenu, sanitizeSvgOrHtml } from './layer-editor.js?v=20270114-openpencil1';
import { computeLayerTransition, renderCardInnerHtml } from './cutroom-icons.js?v=20261215-elements1';
import { BIN_FILTERS, buildMediaLayer, compatibleTracksForKind, defaultMediaDuration, mediaItemMatchesFilter, normalizeMediaItem, thumbnailKindFor, uploadCategoryFor, waveformSvgFromPeaks } from './cutroom/mediaBin.js?v=20261229-media-bin1';

const MIN_CLIP_SECONDS = 0.2;
const ZOOM_STEP = 1.25;
const LABEL_W = 96;
export const DEFAULT_END_HOLD = 0.14;
const FADE_FRACTION = 0.4;
const MAX_DISSOLVE_SECONDS = 0.24;
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const round2 = (n) => Math.round((Number(n) || 0) * 100) / 100;
// A source link marks a shot whose frames come from a generative-board node output.
export const clipLinkedOutput = (node) => /^\d{1,9}:n\d{1,6}$/.test(String(node?.source || ''));

// MM:SS:FF at the Cut Room frame rate.
export function frameTimecode(seconds, fps = TIMELINE_FRAME_RATE) {
    const t = Math.max(0, Number(seconds) || 0);
    const frame = Math.min(fps - 1, Math.round((t - Math.floor(t)) * fps));
    return `${formatClock(t)}:${String(frame).padStart(2, '0')}`;
}

// A frame-snapped seek can land up to half a frame short of the media end.
export function atPlaybackEnd(time, end, fps) {
    return time >= end - 0.5 / fps;
}

// Place shots in strip order. Each board's start_s/end_s are kept as positions (gaps stay visible); boards follow
// one another. A timed shot that starts inside the one before it is a cut: the earlier clip ends where it starts.
export function layoutShots(shots) {
    const clips = [];
    let boardOffset = 0, boardEnd = 0, board = null, cursor = 0;
    for (const shot of shots) {
        if (shot.board !== board) { boardOffset = boardEnd; board = shot.board; }
        const s = Number(shot.start_s), e = Number(shot.end_s);
        const timed = Number.isFinite(s) && Number.isFinite(e) && e > s;
        const duration = timed ? e - s : IMAGE_SEGMENT_SECONDS;
        let start = timed ? boardOffset + s : cursor;
        const prev = clips[clips.length - 1];
        if (timed && prev && prev.board === shot.board && start < cursor - 1e-6 && start > prev.start + 1e-6) {
            prev.end = start; prev.duration = start - prev.start; prev.trimmed = true;
            cursor = start;
            boardEnd = Math.max(boardOffset, ...clips.filter((c) => c.board === shot.board).map((c) => c.end));
        }
        const shifted = start < cursor - 1e-6;
        if (shifted) start = cursor;
        clips.push({ ...shot, boardOffset, start, end: start + duration, duration, shifted });
        cursor = start + duration;
        boardEnd = Math.max(boardEnd, cursor);
    }
    return { clips, duration: cursor };
}

export function clipIndexAt(clips, t) {
    for (let i = clips.length - 1; i >= 0; i -= 1) if (t >= clips[i].start - 1e-6 && t < clips[i].end - 1e-6) return i;
    return clips.length && t >= clips[clips.length - 1].end - 1e-6 ? clips.length - 1 : -1;
}

// Each screenshot holds first, then dissolves into the next one over a fraction of that interval.
const dissolveLength = (interval, duration) => Math.min(FADE_FRACTION * interval, MAX_DISSOLVE_SECONDS / duration);

export function shotFrameAt(stills, progress, endHold = DEFAULT_END_HOLD, duration = 1) {
    const first = stills[0] || '';
    if (stills.length < 2) return { first, next: '', opacity: 0 };
    const interval = (1 - endHold) / (stills.length - 1);
    const segment = Math.max(0, Math.min(stills.length - 1, Math.floor(progress / interval)));
    const next = stills[segment + 1];
    if (!next || next === stills[segment]) return { first: stills[segment], next: '', opacity: 0 };
    const fadeLength = dissolveLength(interval, duration);
    const fadeStart = (segment + 1) * interval - fadeLength;
    const phase = Math.max(0, Math.min(1, (progress - fadeStart) / fadeLength));
    return { first: stills[segment], next, opacity: phase * phase * (3 - 2 * phase) };
}

export function computeSceneSpans(frames = [], clips = []) {
    if (!Array.isArray(frames) || !frames.length || !Array.isArray(clips) || !clips.length) return [];
    const sorted = [...frames].sort((a, b) => (a.order ?? 9999) - (b.order ?? 9999) || a.x - b.x || a.y - b.y);
    const spans = [];
    for (const f of sorted) {
        if (!f || typeof f.id !== 'string') continue;
        const shotKeys = Array.isArray(f.shotKeys) ? new Set(f.shotKeys) : null;
        const matched = [];
        for (let i = 0; i < clips.length; i += 1) {
            const c = clips[i];
            const n = c.node;
            const byKey = Boolean(shotKeys && ((n?.key && shotKeys.has(n.key)) || (n?.screenKey && shotKeys.has(n.screenKey))));
            const byPos = Boolean(
                n && Number.isFinite(n.x) && Number.isFinite(n.y) && Number.isFinite(n.w) && Number.isFinite(n.h) &&
                (n.x + n.w / 2) >= f.x && (n.x + n.w / 2) <= f.x + f.w &&
                (n.y + n.h / 2) >= f.y && (n.y + n.h / 2) <= f.y + f.h,
            );
            if (byKey || byPos) matched.push({ clip: c, index: i });
        }
        if (!matched.length) continue;
        const start = Math.min(...matched.map((m) => m.clip.start));
        const end = Math.max(...matched.map((m) => m.clip.end));
        if (!(end > start)) continue;
        spans.push({
            id: f.id,
            title: f.title || 'Scene',
            color: f.color || 'orange',
            start,
            end,
            duration: round2(end - start),
            clipCount: matched.length,
            firstClipIndex: matched[0].index,
        });
    }
    return spans;
}

// Visible HyperFrame step slices within a layer's [in_offset, in_offset + duration) window.
export function computeHyperframeStepSlices(layer, duration) {
    if (!layer || !Array.isArray(layer.steps) || !layer.steps.length) return [];
    const dur = Number(duration);
    if (!Number.isFinite(dur) || dur <= 0) return [];
    const inOffset = Math.max(0, Number(layer.in_offset ?? layer.source_start) || 0);
    const winEnd = inOffset + dur;
    const layerStart = Math.max(0, Number(layer.start) || 0);
    const slices = [];
    for (let idx = 0; idx < layer.steps.length; idx += 1) {
        const row = layer.steps[idx];
        if (!Array.isArray(row)) continue;
        const stepTime = Math.max(0, Number(row[0]) || 0);
        const nextRow = idx + 1 < layer.steps.length ? layer.steps[idx + 1] : null;
        const nextStepTime = Array.isArray(nextRow) ? Math.max(stepTime, Number(nextRow[0]) || 0) : winEnd;
        const visStart = Math.max(inOffset, stepTime);
        const visEnd = Math.min(winEnd, nextStepTime);
        if (visEnd - visStart <= 0.001) continue;
        slices.push({
            idx,
            stepTime,
            absStart: round2(layerStart + (visStart - inOffset)),
            absEnd: round2(layerStart + (visEnd - inOffset)),
            leftPct: ((visStart - inOffset) / dur) * 100,
            widthPct: ((visEnd - visStart) / dur) * 100,
            title: String(row[1] ?? '').trim() || `Step ${idx + 1}`,
            body: String(row[2] ?? '').trim(),
        });
    }
    return slices;
}

export function parseVttTimestamp(raw) {
    const parts = String(raw || '').trim().replace(',', '.').split(':');
    if (parts.length === 3) {
        return (Number(parts[0]) || 0) * 3600 + (Number(parts[1]) || 0) * 60 + (Number(parts[2]) || 0);
    }
    if (parts.length === 2) {
        return (Number(parts[0]) || 0) * 60 + (Number(parts[1]) || 0);
    }
    return Number(parts[0]) || 0;
}

export function parseVttCues(rawText) {
    const cues = [];
    const lines = String(rawText || '').replace(/\r/g, '').split('\n');
    let i = 0;
    while (i < lines.length) {
        const line = lines[i].trim();
        if (line.includes('-->')) {
            const [left, right] = line.split('-->');
            const start = parseVttTimestamp(left);
            const end = parseVttTimestamp((right || '').trim().split(/\s+/)[0]);
            const body = [];
            i += 1;
            while (i < lines.length && lines[i].trim() !== '') {
                body.push(lines[i].trim());
                i += 1;
            }
            const cleanText = body.join('\n').replace(/<[^>]+>/g, '').trim();
            if (end > start && cleanText) cues.push({ start, end, text: cleanText });
        }
        i += 1;
    }
    return cues;
}

export function createShotTimeline(host, {
    shots = [],
    targetDuration = null,
    markers: initialMarkers = [],
    layers: initialLayers = [],
    scenes: initialScenes = [],
    audio = null,
    projectMedia = { items: [], hyperframes: [] },
    resolveMediaUrl = null,
    resolveWaveformUrl = null,
    onUploadMedia = null,
    onMediaAdded = null,
    onCreateHyperframe = null,
    onRenderBlender3d = null,
    onExportMp4 = null,
    onPreviewEdit = null, onApplyEdit = null,
    onAiSuggestLayers = null,
    onContinuityQa = null,
    onBrandKit = null,
    onUpdateClips = null,
    onSplitClip = null,
    onReorderClips = null,
    onMarkersChange = null,
    onLayersChange = null,
    onUploadAudio = null,
    onRemoveAudio = null,
    onOpenShot = null,
    onShownClip = null,
    onSelectClip = null,
    onSelectLayer = null,
    onAskLayer = null,
    onShotJoin = null,
    onSelectAudioClip = null,
    onSelectScene = null,
    resolveAudioUrl = null,
    initialIndex = null,
    initialTime = null,
} = {}) {
    let { clips, duration: contentEnd } = layoutShots(shots);
    const targetSec = Number.isFinite(Number(targetDuration)) && Number(targetDuration) > 0 ? round2(targetDuration) : null;
    let markers = normalizeTimelineMarkers(initialMarkers);
    let layers = Array.isArray(initialLayers) ? initialLayers.map((l) => ({ ...l })) : [];
    let scenesList = Array.isArray(initialScenes) ? initialScenes.map((s) => ({ ...s })) : [];
    // Captions and cards do not change the board rate. A tutorial step track can still ask for 25.
    const askedFps = layers.map((l) => Number(l.timeline_fps)).find((n) => n === 24 || n === 25);
    const FPS = askedFps || (layers.some((l) => l.steps) ? 25 : TIMELINE_FRAME_RATE);
    const snapFrame = t => Math.round(t * FPS) / FPS;
    const clockAt = t => frameTimecode(t, FPS);
    let sceneStopAt = null;
    let currentAudio = audio && audio.url ? { ...audio } : null;
    let audioDur = Number.isFinite(Number(currentAudio?.duration)) && Number(currentAudio.duration) > 0 ? Number(currentAudio.duration) : 0;
    const isAudioLayer = (l) => l?.kind === 'audio';
    const isCaptionLayer = (l) => l?.kind === 'captions';
    const isVisualLayer = (l) => !isAudioLayer(l) && !isCaptionLayer(l);
    const trackLayers = () => layers.filter((l) => !isAudioLayer(l));
    const genAudio = new Map();
    const vttCache = new Map();
    const waveformCache = new Map();
    let selectedAudioId = null;
    let selectedLayerId = null;
    let selectedStepIndex = null;
    let soloAudioId = null;
    const undoStack = [];
    const redoStack = [];
    const cloneVal = (v) => JSON.parse(JSON.stringify(v));
    const snapshotState = () => ({
        clips: clips.map((c) => ({ start: c.start, end: c.end, duration: c.duration })),
        layers: cloneVal(layers),
        markers: cloneVal(markers),
    });
    const pushUndo = () => {
        undoStack.push(snapshotState());
        if (undoStack.length > 50) undoStack.shift();
        redoStack.length = 0;
    };
    const sameTrack = (a,b) => a === b || Boolean(a?.lane && a.lane === b?.lane && a.kind === b.kind);
    const isAudioEffectiveMuted = (layer) => {
        const soloLayer = soloAudioId ? layers.find(x => x.id === soloAudioId) : null;
        return Boolean(muted || layer.muted || (soloLayer && !sameTrack(layer, soloLayer)));
    };
    const ensureWaveform = (layer) => {
        const rel = String(layer.media_path || '').trim();
        if (!rel || !resolveWaveformUrl) return null;
        if (waveformCache.has(rel)) return waveformCache.get(rel);
        const url = resolveWaveformUrl(rel);
        if (!url) return null;
        waveformCache.set(rel, null);
        fetch(url, { credentials: 'same-origin' })
            .then((r) => (r.ok ? r.json() : null))
            .then((data) => {
                if (!el.isConnected || !Array.isArray(data?.peaks)) return;
                waveformCache.set(rel, { peaks: data.peaks, duration_s: Number(data.duration_s) || 0 });
                renderTracks();
            })
            .catch(() => {});
        return null;
    };
    const waveformSvgHtml = (entry, layer = null) => {
        const allPeaks = Array.isArray(entry) ? entry : entry?.peaks;
        if (!Array.isArray(allPeaks) || !allPeaks.length) return '';
        let peaks = allPeaks;
        const srcDur = Number(entry?.duration_s) || 0;
        if (layer && srcDur > 0.05) {
            const s0 = Math.max(0, Number(layer.source_start) || 0);
            const dur = Math.max(0.05, Number(layer.duration) || srcDur);
            if (s0 > 0.01 || dur < srcDur - 0.05) {
                const i0 = Math.max(0, Math.min(allPeaks.length - 1, Math.floor((s0 / srcDur) * allPeaks.length)));
                const i1 = Math.max(i0 + 1, Math.min(allPeaks.length, Math.ceil(((s0 + dur) / srcDur) * allPeaks.length)));
                peaks = allPeaks.slice(i0, i1);
            }
        }
        const step = Math.max(1, Math.floor(peaks.length / 80));
        const sampled = peaks.filter((_, idx) => idx % step === 0);
        const bars = sampled.map((pk, idx) => {
            const h = Math.max(2, Math.round(Math.min(1, Number(pk) || 0) * 20));
            const y = Math.round((24 - h) / 2);
            return `<rect x="${idx * 2}" y="${y}" width="1.3" height="${h}" rx="0.6"/>`;
        }).join('');
        return `<svg class="shot-tl-waveform" viewBox="0 0 ${sampled.length * 2} 24" preserveAspectRatio="none" aria-hidden="true">${bars}</svg>`;
    };
    const layerSpan = (layer, fallbackDur = MIN_CLIP_SECONDS) => {
        const start = Math.max(0, Number(layer.start) || 0);
        const duration = Math.max(isAudioLayer(layer) ? 0.001 : MIN_CLIP_SECONDS, Number(layer.duration) || fallbackDur);
        return { start, end: start + duration, duration };
    };
    const audioSpan = (layer) => layerSpan(layer, genAudio.get(layer.id)?.duration || MIN_CLIP_SECONDS);
    const layerEnd = () => layers.reduce((end, l) => {
        const s = isAudioLayer(l) ? audioSpan(l) : layerSpan(l, 2);
        return Math.max(end, s.end);
    }, 0);
    const genAudioEnd = () => layers.filter(isAudioLayer).reduce((end, l) => Math.max(end, audioSpan(l).end), 0);

    const mediaSrcFor = (relOrUrl) => {
        const raw = String(relOrUrl || '').trim();
        if (!raw) return '';
        if (/^(?:\/(?!\/)|blob:|https?:)/i.test(raw)) return raw;
        return resolveMediaUrl ? resolveMediaUrl(raw) : raw;
    };

    const ensureVttLoaded = (layer) => {
        const url = mediaSrcFor(layer.media_path || layer.url);
        if (!url || vttCache.has(url)) return vttCache.get(url) || [];
        vttCache.set(url, []);
        fetch(url, { credentials: 'same-origin' })
            .then((r) => (r.ok ? r.text() : ''))
            .then((txt) => {
                if (!el.isConnected) return;
                vttCache.set(url, parseVttCues(txt));
                paint();
            })
            .catch(() => {});
        return [];
    };

    const effectiveEnd = () => Math.max(contentEnd, targetSec || 0, audioDur || 0, layerEnd(), 1 / FPS);
    let total = Math.max(contentEnd, 1 / FPS);
    let projectDuration = getTimelineProjectDuration(effectiveEnd());
    const minZoomFor = (dur) => Math.max(TIMELINE_MIN_ZOOM, Math.min(TIMELINE_MAX_ZOOM, getTimelineZoomForVisibleDuration(dur)));
    let minZoom = minZoomFor(projectDuration);
    let zoom = Math.max(minZoom, getTimelineInitialContentZoom(effectiveEnd()));

    let time = 0, playing = false, raf = 0, playFrom = 0, playAt = 0;
    let selectedIndex = clips.length ? (Number.isInteger(initialIndex) && initialIndex >= 0 && initialIndex < clips.length ? initialIndex : 0) : -1;
    if (selectedIndex > 0) time = clips[selectedIndex].start; // rebuilt around a held selection: park the playhead on it
    let snapEnabled = true;
    let rippleEnabled = true;
    let muted = false;
    let scrubbing = null;
    let dragEdit = null;
    const images = clips.map(() => []);

    let audioEl = null;
    const attachAudioElement = (info) => {
        if (audioEl) { try { audioEl.pause(); audioEl.src = ''; } catch {} audioEl = null; }
        currentAudio = info && info.url ? { ...info } : null;
        if (!currentAudio) { audioDur = 0; return; }
        audioEl = new Audio(currentAudio.url);
        audioEl.preload = 'metadata';
        audioEl.muted = muted;
        const element = audioEl;
        element.addEventListener('loadedmetadata', () => {
            if (audioEl === element && Number.isFinite(element.duration) && element.duration > 0) {
                audioDur = round2(element.duration);
                refreshScaleAndRender();
            }
        });
    };
    if (currentAudio) attachAudioElement(currentAudio);

    const resolveAnyAudioUrl = (layer) => {
        const direct = resolveAudioUrl ? resolveAudioUrl(layer) : '';
        if (direct) return String(direct);
        return mediaSrcFor(layer.media_path || layer.url);
    };

    const releaseMediaEl = (elMedia) => {
        if (!elMedia) return;
        try {
            elMedia.pause();
            elMedia.removeAttribute('src');
            elMedia.load?.();
        } catch {}
    };

    const isAudioNearWindow = (layer, t = time) => {
        const { start, end } = audioSpan(layer);
        return t >= start - 2 && t <= end + 12;
    };

    const ensureGenAudio = (layer) => {
        if (!layer?.id) return null;
        const url = resolveAnyAudioUrl(layer);
        if (!url) return null;
        const existing = genAudio.get(layer.id);
        if (existing && existing.url === url) {
            existing.el.muted = Boolean(muted || layer.muted);
            return existing;
        }
        if (existing) releaseMediaEl(existing.el);
        const element = new Audio(url);
        element.preload = 'metadata';
        element.muted = Boolean(muted || layer.muted);
        const entry = { el: element, url, duration: 0 };
        element.addEventListener('loadedmetadata', () => {
            if (genAudio.get(layer.id) !== entry || !Number.isFinite(element.duration) || element.duration <= 0) return;
            entry.duration = round2(element.duration);
            if (!(Number(layer.duration) > 0)) refreshScaleAndRender();
        });
        genAudio.set(layer.id, entry);
        return entry;
    };

    const attachGenAudio = () => {
        const audioLayers = layers.filter(isAudioLayer);
        const nearIds = new Set();
        const poolCap = 8;
        let attachedCount = 0;
        for (const layer of audioLayers) {
            if (!isAudioNearWindow(layer)) continue;
            nearIds.add(layer.id);
            ensureGenAudio(layer);
            attachedCount += 1;
        }
        // Keep a few initial tracks metadata-ready when timelines start with empty pre-roll
        if (attachedCount < 3) {
            for (const layer of audioLayers.slice(0, 4)) {
                nearIds.add(layer.id);
                ensureGenAudio(layer);
            }
        }
        for (const [id, entry] of [...genAudio.entries()]) {
            const owner = audioLayers.find((l) => l.id === id);
            if (!owner || (!nearIds.has(id) && genAudio.size > poolCap)) {
                releaseMediaEl(entry.el);
                genAudio.delete(id);
            }
        }
    };
    attachGenAudio();

    const syncGenAudio = () => {
        attachGenAudio();
        const audioLayers = layers.filter(isAudioLayer);
        const voiceActiveNow = audioLayers.some((l) => {
            if (isAudioEffectiveMuted(l)) return false;
            if (String(l.stem || '').toLowerCase() === 'music') return false;
            const { start, end } = audioSpan(l);
            return time >= start - 1e-6 && time < end - 1e-6;
        });
        for (const layer of audioLayers) {
            const { start, end, duration } = audioSpan(layer);
            const activeNow = time >= start - 1e-6 && time < end - 1e-6;
            const entry = activeNow ? ensureGenAudio(layer) : genAudio.get(layer.id);
            if (!entry) continue;
            const a = entry.el;
            const isMuted = isAudioEffectiveMuted(layer);
            a.muted = isMuted;
            if (!activeNow) { if (!a.paused) a.pause(); continue; }
            const localT = time - start;
            const baseVol = Math.max(0, Math.min(1, Number(layer.volume ?? 1)));
            const isMusicBed = String(layer.stem || '').toLowerCase() === 'music';
            const duckGain = isMusicBed && voiceActiveNow ? 0.55 : 1;
            const fadeIn = Math.max(0, Number(layer.fade_in) || 0);
            const fadeOut = Math.max(0, Number(layer.fade_out) || 0);
            let env = 1;
            if (fadeIn > 0 && localT < fadeIn) env = Math.min(env, localT / fadeIn);
            if (fadeOut > 0 && localT > duration - fadeOut) env = Math.min(env, Math.max(0, (duration - localT) / fadeOut));
            try { a.volume = Math.max(0, Math.min(1, baseVol * env * duckGain)); } catch {}
            const srcOffset = Math.max(0, Number(layer.source_start) || 0) + localT;
            if (Number.isFinite(a.duration) && srcOffset >= a.duration) { a.pause(); continue; }
            const targetTime = a.duration ? Math.min(Math.max(0, a.duration - 0.02), srcOffset) : srcOffset;
            try {
                if (a.playbackRate !== playbackRate) a.playbackRate = playbackRate;
                if (!playing || isMuted) {
                    if (!a.paused) a.pause();
                    if (Math.abs((a.currentTime || 0) - targetTime) > 0.02) a.currentTime = targetTime;
                } else if (a.paused) {
                    a.currentTime = targetTime;
                    a.play().catch(() => {});
                } else if (Math.abs((a.currentTime || 0) - targetTime) > 0.12) {
                    a.currentTime = targetTime;
                }
            } catch { /* metadata not ready yet */ }
        }
    };

    const el = document.createElement('div');
    el.className = 'shot-tl';
    el.tabIndex = 0;
    el.setAttribute('role', 'group');
    el.setAttribute('aria-keyshortcuts', 'Enter Space Home End ArrowLeft ArrowRight Shift+PageUp Shift+PageDown');
    el.setAttribute('aria-label', 'Storyboard timeline editor');
    el.innerHTML = `
        <aside class="shot-tl-bin" data-tl-bin aria-label="Media bin">
            <div class="shot-tl-bin-head">
                <h3 class="shot-tl-bin-title">Media</h3>
                <button type="button" class="shot-tl-bin-import" data-tl-bin-import title="Import media files">Import</button>
                <input type="file" accept="image/*,video/*,audio/mpeg,audio/wav,audio/x-wav,audio/mp4,audio/ogg,.mp3,.wav,.m4a,.ogg,.svg,.vtt,.pdf" data-tl-bin-file hidden multiple>
            </div>
            <div class="shot-tl-bin-filters" data-tl-bin-filters role="group" aria-label="Filter media"></div>
            <div class="shot-tl-bin-preview" data-tl-bin-preview hidden></div>
            <div class="shot-tl-bin-status" data-tl-bin-status role="status" aria-live="polite" hidden></div>
            <div class="shot-tl-bin-list" data-tl-bin-list role="list" aria-label="Project media"></div>
            <p class="shot-tl-bin-hint" data-tl-bin-hint>Import images, video, or audio, or drop files here.</p>
        </aside>
        <div class="shot-tl-preview">
            <img data-tl-frame alt="" hidden>
            <img data-tl-next-image alt="" aria-hidden="true" hidden>
            <video data-tl-clip-video playsinline preload="auto" hidden aria-label="Shot video preview"></video>
            <video data-tl-previz-video playsinline preload="auto" muted hidden aria-label="Blender previz preview"></video>
            <video data-tl-final-video playsinline preload="auto" hidden aria-label="Final rendered video preview"></video>
            <div class="shot-tl-split-overlay" data-tl-split-overlay hidden>
                <span class="shot-tl-split-badge is-left">Previz</span>
                <span class="shot-tl-split-badge is-right">Final</span>
                <div class="shot-tl-split-handle" data-tl-split-handle role="slider" tabindex="0" aria-label="Split wipe position" aria-valuemin="5" aria-valuemax="95" aria-valuenow="50"><span></span></div>
            </div>
            <div class="shot-tl-stage-overlays" data-tl-stage-overlays aria-label="Stage overlays">
                <div class="shot-tl-stage-guide-x" data-tl-stage-guide-x hidden></div>
                <div class="shot-tl-stage-guide-y" data-tl-stage-guide-y hidden></div>
            </div>
            <p class="shot-tl-vtt-caption" data-tl-vtt-caption hidden></p>
            <p class="shot-tl-noimage" data-tl-noimage role="status" hidden>No image for this shot yet</p>
            <div class="erd-dock erd-dock-right shot-tl-preview-mode" data-tl-preview-mode hidden role="group" aria-label="Preview source">
                <button type="button" class="erd-dock-button" data-tl-mode="stills" aria-pressed="true">Program</button>
                <button type="button" class="erd-dock-button" data-tl-mode="previz" aria-pressed="false" hidden>Previz</button>
                <button type="button" class="erd-dock-button" data-tl-mode="final" aria-pressed="false" hidden>Final</button>
                <button type="button" class="erd-dock-button" data-tl-mode="split" aria-pressed="false" hidden title="Compare Previz and Final side by side">Split</button>
            </div>
            <div class="erd-dock erd-dock-left shot-tl-transport" role="group" aria-label="Playback">
                <button type="button" class="erd-dock-button" data-tl-prev aria-label="Previous shot" title="Previous shot"><svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M2.5 3h1.8v10H2.5zM13 3v10L5 8z"/></svg></button>
                <button type="button" class="erd-dock-button" data-tl-play aria-label="Play" title="Play (Space)"><svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M4 2.5v11L13 8z"/></svg><svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M3 3h3.5v10H3zm6.5 0H13v10H9.5z"/></svg></button>
                <button type="button" class="erd-dock-button" data-tl-next aria-label="Next shot" title="Next shot"><svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M11.7 3h1.8v10h-1.8zM3 3v10l8-5z"/></svg></button>
                <span class="erd-dock-divider"></span>
                <span class="shot-tl-time" title="Enter rewinds during playback or replays at the end" data-tl-time aria-live="off"></span>
                <label class="shot-tl-shot-fade">Fade
                    <input type="number" data-tl-shot-fade="in" min="0" max="2" step="0.1" value="0" aria-label="Shot fade in seconds" title="Fade this shot in, and dissolve from the previous shot">
                    <input type="number" data-tl-shot-fade="out" min="0" max="2" step="0.1" value="0" aria-label="Shot fade out seconds" title="Fade this shot out into the next shot">
                </label>
                <select class="shot-tl-speed" data-tl-speed aria-label="Playback speed" title="Playback speed">
                    <option value="0.5">0.5x</option>
                    <option value="0.75">0.75x</option>
                    <option value="1" selected>1x</option>
                    <option value="1.25">1.25x</option>
                    <option value="1.5">1.5x</option>
                    <option value="2">2x</option>
                </select>
                <button type="button" class="erd-dock-button" data-tl-cc aria-label="Show captions" title="Toggle caption preview" aria-pressed="false" hidden>CC</button>
                <span class="erd-dock-divider" data-tl-mute-divider hidden></span>
                <button type="button" class="erd-dock-button" data-tl-mute aria-pressed="false" aria-label="Mute audio" title="Mute audio" hidden><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 6.2h2.6l3.4-3v9.6l-3.4-3H2.5z" fill="currentColor" stroke="none"/><path d="M10.8 5.6a3.4 3.4 0 0 1 0 4.8M12.6 3.8a6 6 0 0 1 0 8.4"/></svg><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 6.2h2.6l3.4-3v9.6l-3.4-3H2.5z" fill="currentColor" stroke="none"/><path d="M10.5 5.8l3.5 4.4M14 5.8l-3.5 4.4"/></svg></button>
                <span class="erd-dock-divider"></span>
                <button type="button" class="erd-dock-button" data-tl-fullscreen aria-pressed="false" aria-label="Fullscreen preview" title="Fullscreen preview (F)"><svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 6V2.5H6M10 2.5h3.5V6M13.5 10v3.5H10M6 13.5H2.5V10"/></svg><svg width="15" height="15" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 2.5V6H2.5M13.5 6H10V2.5M10 13.5V10h3.5M2.5 10H6v3.5"/></svg></button>
            </div>
        </div>
        <input type="file" accept="audio/*,.mp3,.wav,.m4a,.ogg" data-tl-audio-file hidden>
        <div class="shot-tl-stage">
            <div class="shot-tl-scroll" data-tl-scroll>
                <div class="shot-tl-timeline-wrap" data-tl-timeline-wrap>
                    <div class="shot-tl-track-labels" data-tl-track-labels></div>
                    <div class="shot-tl-track" data-tl-track>
                        <div class="shot-tl-ruler" data-tl-ruler></div>
                        <div class="shot-tl-scenes" data-tl-scenes aria-label="Chapters and scenes" hidden></div>
                        <div class="shot-tl-markers" data-tl-markers aria-label="Beat markers"></div>
                        <div class="shot-tl-row shot-tl-frames" data-tl-frames aria-label="Video track"></div>
                        <div class="shot-tl-row shot-tl-captions" data-tl-captions aria-label="Shot titles"></div>
                        <div class="shot-tl-extra-layers" data-tl-extra-layers aria-label="Visual and caption layers"></div>
                        <div class="shot-tl-row shot-tl-audio" data-tl-audio aria-label="Soundtrack" hidden></div>
                        <div class="shot-tl-gen-audio" data-tl-gen-audio aria-label="Audio tracks"></div>
                        <div class="shot-tl-snap-guide" data-tl-snap-guide hidden></div>
                        <div class="shot-tl-playhead" data-tl-playhead role="slider" aria-label="Playhead" aria-valuemin="0"></div>
                    </div>
                </div>
            </div>
            <div class="erd-dock erd-dock-left shot-tl-footer-tools" role="group" aria-label="Timeline layers">
                <button type="button" class="erd-dock-button" data-tl-add-layer title="Add text, SVG, widget, HyperFrame, audio stem, or captions">+ Layer</button>
            </div>
            <div class="erd-dock erd-dock-right shot-tl-zoom-dock" role="group" aria-label="Timeline zoom">
                <button type="button" class="erd-dock-button" data-tl-zoom-out aria-label="Zoom out timeline" title="Zoom out timeline">&minus;</button>
                <span class="shot-tl-zoom-label" data-tl-zoom></span>
                <button type="button" class="erd-dock-button" data-tl-zoom-in aria-label="Zoom in timeline" title="Zoom in timeline">+</button>
            </div>
        </div>`;
    host.replaceChildren(el);

    const $ = (s) => el.querySelector(s);
    const previewEl = $('.shot-tl-preview');
    const stageLocked = () => playing && Boolean(previewEl && document.fullscreenElement === previewEl);
    const FONT_FAMILIES = [['', 'Font'], ['inherit', 'System'], ['Georgia, serif', 'Georgia'], ['ui-monospace, Menlo, monospace', 'Mono']];
    const patchLayer = (layer, patch) => {
        pushUndo();
        Object.assign(layer, patch);
        onLayersChange?.(layers);
        syncStageOverlays();
    };
    const stageActionsHtml = (layer) => {
        const id = esc(layer.id);
        const text = layer.kind === 'text' ? `
            <select data-stage-field="font_family" data-stage-action-layer="${id}" aria-label="Font family" title="Font family">${FONT_FAMILIES.map(([v, label]) => `<option value="${esc(v)}"${(layer.font_family || '') === v ? ' selected' : ''}>${label}</option>`).join('')}</select>
            <input type="number" data-stage-field="font_size" data-stage-action-layer="${id}" min="12" max="96" value="${Number(layer.font_size) || 28}" aria-label="Font size" title="Font size">
            <button type="button" data-stage-action="bold" data-stage-action-layer="${id}" aria-pressed="${Number(layer.font_weight) >= 700}" title="Bold">B</button>
            <button type="button" data-stage-action="italic" data-stage-action-layer="${id}" aria-pressed="${layer.font_style === 'italic'}" title="Italic"><em>I</em></button>` : '';
        const align = ['left', 'center', 'right', 'top', 'middle', 'bottom'].map((dir) => `<button type="button" data-stage-action="align" data-align="${dir}" data-stage-action-layer="${id}" title="Align ${dir}">${dir[0].toUpperCase()}</button>`).join('');
        return `${text}${align}<input type="number" data-stage-field="fade_in" data-stage-action-layer="${id}" min="0" max="3" step="0.1" value="${Number(layer.fade_in) || 0}" aria-label="Object fade in seconds" title="Object fade in"><input type="number" data-stage-field="fade_out" data-stage-action-layer="${id}" min="0" max="3" step="0.1" value="${Number(layer.fade_out) || 0}" aria-label="Object fade out seconds" title="Object fade out"><button type="button" data-stage-action="ask" data-stage-action-layer="${id}" title="Ask the agent about this object">Ask AI</button><button type="button" data-stage-action="edit" data-stage-action-layer="${id}" title="Edit text, icon, style, and animation">Edit</button><button type="button" data-stage-action="dup" data-stage-action-layer="${id}" title="Duplicate element">Copy</button><button type="button" data-stage-action="del" data-stage-action-layer="${id}" title="Delete element">&times;</button>`;
    };
    const speedSel = $('[data-tl-speed]');
    const fullscreenBtn = $('[data-tl-fullscreen]');
    let playbackRate = 1;
    const scroll = $('[data-tl-scroll]'), trackLabels = $('[data-tl-track-labels]'), track = $('[data-tl-track]'), ruler = $('[data-tl-ruler]'), scenesLayer = $('[data-tl-scenes]');
    const markersLayer = $('[data-tl-markers]'), framesRow = $('[data-tl-frames]'), captionsRow = $('[data-tl-captions]');
    const playhead = $('[data-tl-playhead]'), snapGuide = $('[data-tl-snap-guide]');
    const frameImg = $('[data-tl-frame]'), noImage = $('[data-tl-noimage]');
    const nextImage = $('[data-tl-next-image]');
    const clipVideo = $('[data-tl-clip-video]');
    const stageOverlays = $('[data-tl-stage-overlays]');
    const vttCaptionEl = $('[data-tl-vtt-caption]');
    const previzVideo = $('[data-tl-previz-video]'), finalVideo = $('[data-tl-final-video]'), previewModeDock = $('[data-tl-preview-mode]');
    const previzModeBtn = previewModeDock?.querySelector('[data-tl-mode="previz"]');
    const finalModeBtn = previewModeDock?.querySelector('[data-tl-mode="final"]');
    const splitModeBtn = previewModeDock?.querySelector('[data-tl-mode="split"]');
    const splitOverlay = $('[data-tl-split-overlay]');
    const splitHandle = $('[data-tl-split-handle]');
    let previewMode = 'stills';
    let splitPct = 50;
    let previzInfo = null;
    let finalInfo = null;
    let qaPins = [];
    let onQaPinClick = null;
    const applySplitVisual = () => {
        if (splitHandle) {
            splitHandle.style.left = `${splitPct}%`;
            splitHandle.setAttribute('aria-valuenow', String(Math.round(splitPct)));
        }
        if (finalVideo) {
            finalVideo.style.clipPath = previewMode === 'split' ? `inset(0 0 0 ${splitPct}%)` : '';
        }
    };
    const syncPreviewModeDock = () => {
        const hasPreviz = Boolean(previzInfo?.url && previzVideo?.getAttribute('src'));
        const hasFinal = Boolean(finalInfo?.url && finalVideo?.getAttribute('src'));
        if (previzModeBtn) {
            previzModeBtn.hidden = !hasPreviz;
            previzModeBtn.title = previzInfo?.version ? `Watch Blender previz (${previzInfo.version})` : 'Watch Blender previz';
        }
        if (finalModeBtn) {
            finalModeBtn.hidden = !hasFinal;
            finalModeBtn.title = finalInfo?.version ? `Watch final render (${finalInfo.version})` : 'Watch final render';
        }
        if (splitModeBtn) {
            splitModeBtn.hidden = !(hasPreviz && hasFinal);
        }
        if (previewModeDock) previewModeDock.hidden = !hasPreviz && !hasFinal;
    };
    const syncPrevizMute = () => {
        const usesFinalAudio = previewMode === 'final' || previewMode === 'split';
        if (previzVideo) previzVideo.muted = usesFinalAudio ? true : Boolean(audioEl || genAudio.size || muted);
        if (finalVideo) finalVideo.muted = usesFinalAudio ? Boolean(muted) : true;
        if (audioEl) audioEl.muted = usesFinalAudio ? true : Boolean(muted);
        if (usesFinalAudio) {
            genAudio.forEach((entry) => { entry.el.muted = true; });
        } else {
            genAudio.forEach((entry) => { entry.el.muted = Boolean(muted || entry.layer?.muted); });
        }
    };
    const setPreviewMode = (mode) => {
        const canPreviz = Boolean(previzInfo?.url && previzVideo?.getAttribute('src'));
        const canFinal = Boolean(finalInfo?.url && finalVideo?.getAttribute('src'));
        if (mode === 'split' && canPreviz && canFinal) {
            previewMode = 'split';
        } else if (mode === 'final' && canFinal) {
            previewMode = 'final';
        } else if (mode === 'previz' && canPreviz) {
            previewMode = 'previz';
        } else {
            previewMode = 'stills';
        }
        previewModeDock?.querySelectorAll('[data-tl-mode]').forEach((btn) => {
            btn.setAttribute('aria-pressed', String(btn.dataset.tlMode === previewMode));
        });
        if (splitOverlay) splitOverlay.hidden = previewMode !== 'split';
        applySplitVisual();
        if (previewMode !== 'previz' && previewMode !== 'split' && previzVideo) {
            try { previzVideo.pause(); } catch {}
        }
        if (previewMode !== 'final' && previewMode !== 'split' && finalVideo) {
            try { finalVideo.pause(); } catch {}
        }
        syncPrevizMute();
        if (playing) {
            const vids = previewMode === 'split' ? [previzVideo, finalVideo] : previewMode === 'final' ? [finalVideo] : previewMode === 'previz' ? [previzVideo] : [];
            for (const v of vids) {
                if (!v?.getAttribute('src')) continue;
                try {
                    v.playbackRate = playbackRate;
                    v.currentTime = Math.min(v.duration || time, time);
                } catch {}
                v.play().catch(() => {});
            }
        }
        paint();
    };
    splitHandle?.addEventListener('pointerdown', (e) => {
        e.stopPropagation();
        e.preventDefault();
        splitHandle.setPointerCapture?.(e.pointerId);
        const onMove = (ev) => {
            const r = previewEl.getBoundingClientRect();
            splitPct = Math.max(5, Math.min(95, ((ev.clientX - r.left) / Math.max(1, r.width)) * 100));
            applySplitVisual();
        };
        const onUp = () => {
            window.removeEventListener('pointermove', onMove);
            window.removeEventListener('pointerup', onUp);
        };
        window.addEventListener('pointermove', onMove);
        window.addEventListener('pointerup', onUp);
    });
    splitHandle?.addEventListener('keydown', (e) => {
        if (e.key === 'ArrowLeft') { splitPct = Math.max(5, splitPct - 5); applySplitVisual(); e.preventDefault(); }
        if (e.key === 'ArrowRight') { splitPct = Math.min(95, splitPct + 5); applySplitVisual(); e.preventDefault(); }
    });
    previewModeDock?.addEventListener('click', (e) => {
        const btn = e.target.closest('[data-tl-mode]');
        if (!btn) return;
        e.stopPropagation();
        setPreviewMode(btn.dataset.tlMode);
        if (e.detail) el.focus({ preventScroll: true });
    });
    const pct = (t) => `${(t / projectDuration) * 100}%`;

    const buildSnapPoints = (excludeIdx = -1, excludeLayerId = null) => {
        const pts = [{ time: 0, track: 'timeline', id: 'start', edge: 'start' }];
        if (targetSec != null) pts.push({ time: targetSec, track: 'target', id: 'target', edge: 'end' });
        if (time > 0) pts.push({ time, track: 'playhead', id: 'playhead', edge: 'playhead' });
        for (const m of markers) pts.push({ time: m.time, track: 'marker', id: m.id, edge: 'start' });
        clips.forEach((c, i) => {
            if (i === excludeIdx) return;
            pts.push({ time: c.start, track: 'shot', id: `s-${i}`, edge: 'start' });
            pts.push({ time: c.end, track: 'shot', id: `s-${i}`, edge: 'end' });
        });
        layers.forEach((l) => {
            if (excludeLayerId != null && String(l.id) === String(excludeLayerId)) return;
            const sp = isAudioLayer(l) ? audioSpan(l) : layerSpan(l, 2);
            pts.push({ time: sp.start, track: l.kind || 'layer', id: `l-${l.id}`, edge: 'start' });
            pts.push({ time: sp.end, track: l.kind || 'layer', id: `l-${l.id}`, edge: 'end' });
        });
        return pts;
    };

    const showSnapGuide = (guideTime) => {
        if (guideTime == null) { snapGuide.hidden = true; return; }
        snapGuide.style.left = pct(guideTime);
        snapGuide.dataset.label = formatTimelineSnapTime(guideTime);
        snapGuide.hidden = false;
    };

    // Pack only disjoint clips of the same type and named lane together.
    const pack = (items, span) => {
        const rows = [];
        for (const item of [...items].sort((a,b) => a.start - b.start)) {
            const row = rows.find(r => item.lane && r[0].kind === item.kind &&
                r[0].lane === item.lane && span(r.at(-1)).end <= span(item).start + 1e-6);
            if (row) row.push(item);
            else rows.push([item]);
        }
        return rows;
    };
    const renderTracks = () => {
        const layerRows = pack(trackLayers(), layerSpan);
        const audioLayerList = pack(layers.filter(isAudioLayer), audioSpan);
        const hasShotVideoAudio = clips.some((c) => Boolean(c.media_path) && !c.muted);

        framesRow.innerHTML = clips.map((c, i) => {
            const stills = images[i];
            const cls = ['shot-tl-clip', stills.length ? 'has-image' : '', c.media_path ? 'has-media' : '', i === selectedIndex ? 'is-selected' : '', i === shownIndex ? 'is-current' : ''].filter(Boolean).join(' ');
            const lastHold = c.end_hold ?? DEFAULT_END_HOLD;
            const interval = (1 - lastHold) / Math.max(1, stills.length - 1);
            const fadeShare = (dissolveLength(interval, c.duration) / interval) * 100;
            const thumbnails = stills.map(({ thumb }, index) => {
                const last = index === stills.length - 1;
                const width = stills.length === 1 ? 1 : last ? lastHold : interval;
                return `<span style="flex-grow:${width};--fade-share:${last ? 0 : fadeShare}%"><img src="${esc(thumb)}" alt="" draggable="false"></span>`;
            }).join('');
            return `<div class="${cls}" data-tl-clip="${i}" style="left:${pct(c.start)};width:${pct(c.duration)}" title="${esc(c.note || c.caption || '')}">
                <div class="shot-tl-filmstrip" aria-hidden="true">${thumbnails}</div>
                <span class="shot-tl-handle shot-tl-handle-l" data-tl-trim="l" data-tl-clip-idx="${i}" title="Drag to trim start"></span>
                <span class="shot-tl-clip-clock">${esc(formatClock(c.start))}</span>
                <span class="shot-tl-clip-dur">${round2(c.duration).toFixed(2)}s</span>
                <span class="shot-tl-handle shot-tl-handle-r" data-tl-trim="r" data-tl-clip-idx="${i}" title="Drag to trim end"></span>
            </div>`;
        }).join('');
        captionsRow.innerHTML = clips.map((c, i) => {
            const rawCaption = c.caption || `Shot ${i + 1}`;
            const label = scenesList.length ? `${rawCaption} · ${round2(c.duration).toFixed(1)}s` : rawCaption;
            const typeLabel = c.content_type === 'intro_3d' ? '3D' : c.content_type === 'presentation' ? '2D' : c.content_type === 'hybrid' ? 'Mix' : '';
            const logoOnly = /\b(logo|wordmark|lockup|title card)\b/i.test(`${c.caption || ''} ${c.note || ''}`);
            const mismatch = (c.content_type === 'intro_3d' && logoOnly) || (!c.content_type && logoOnly);
            const badge = typeLabel ? `<span class="shot-tl-type${mismatch ? ' is-type-mismatch' : ''}" title="${mismatch ? 'Logo spin does not match a 3D intro beat' : 'Content type'}">${typeLabel}</span>` : (mismatch ? `<span class="shot-tl-type is-type-mismatch" title="Previs would spin a logo. Set this beat to 3D intro or presentation.">!</span>` : '');
            const linked = clipLinkedOutput(c.node);
            const linkedBadge = linked ? '<span class="shot-tl-type shot-tl-linked-badge" title="Linked to a generated output">GEN</span>' : '';
            return `<button type="button" class="shot-tl-cap${i === selectedIndex ? ' is-selected' : ''}${i === shownIndex ? ' is-current' : ''}${mismatch ? ' is-type-mismatch' : ''}${linked ? ' has-linked-output' : ''}" data-tl-cap="${i}" style="left:${pct(c.start)};width:${pct(c.duration)}" title="${esc(c.note || rawCaption)}" aria-label="${esc(`Shot ${i + 1}: ${rawCaption}, ${clockAt(c.start)} to ${clockAt(c.end)}${linked ? ', linked generated output' : ''}`)}">${badge}${linkedBadge}${esc(label)}</button>`;
        }).join('');
        const extraLayersEl = $('[data-tl-extra-layers]');
        if (extraLayersEl) {
            extraLayersEl.innerHTML = layerRows.map(row => `<div class="shot-tl-row shot-tl-overlay-row">${row.map((layer) => {
                const { start, end, duration } = layerSpan(layer, 2);
                const kind = layer.kind || 'text';
                const laneName = layer.lane || (kind === 'hyperframe' ? 'HyperFrame' : kind === 'captions' ? 'Captions' : kind === 'card' ? 'Card' : kind.charAt(0).toUpperCase() + kind.slice(1));
                const rawLabel = layer.title || layer.name || layer.text || layer.composition_slug || layer.slug || layer.media_path || laneName;
                const mediaBase = layer.media_path ? String(layer.media_path).split('/').pop() : '';
                const label = kind === 'captions' && mediaBase ? `CC · ${mediaBase}` : rawLabel;
                const sel = layer.id === selectedLayerId ? ' is-selected' : '';
                const inAnim = String(layer.animation || 'none');
                const exitRaw = String(layer.exit_animation || 'auto');
                const exitAnim = exitRaw === 'auto' ? (inAnim !== 'none' ? 'fade' : 'none') : exitRaw;
                const inDur = Math.max(0.05, Number(layer.anim_in_s ?? 0.45));
                const outDur = Math.min(0.4, inDur);
                const inPct = inAnim !== 'none' ? Math.min(45, Math.max(5, (inDur / Math.max(0.1, duration)) * 100)) : 0;
                const outPct = exitAnim !== 'none' ? Math.min(35, Math.max(5, (outDur / Math.max(0.1, duration)) * 100)) : 0;
                const fxInHtml = inPct > 0 ? `<span class="shot-tl-fx-ramp is-in is-fx-${esc(inAnim)}" style="width:${inPct.toFixed(1)}%" title="${esc(`In: ${inAnim} (${inDur.toFixed(2)}s)`)}"></span>` : '';
                const fxOutHtml = outPct > 0 ? `<span class="shot-tl-fx-ramp is-out is-fx-${esc(exitAnim)}" style="width:${outPct.toFixed(1)}%" title="${esc(`Out: ${exitAnim} (${outDur.toFixed(2)}s)`)}"></span>` : '';
                const fxParts = [];
                if (inAnim !== 'none') fxParts.push(`${inAnim} ${inDur.toFixed(2).replace(/\.00$/, '')}s`);
                if (exitAnim !== 'none' && exitAnim !== inAnim) fxParts.push(`out:${exitAnim}`);
                const fxBadgeHtml = fxParts.length ? `<span class="shot-tl-fx-badge" title="${esc(`Transition: ${fxParts.join(' · ')}`)}">${esc(fxParts.join(' · '))}</span>` : '';
                const animInfo = fxParts.length ? ` [${fxParts.join(' · ')}]` : '';
                const stepSlices = kind === 'hyperframe' ? computeHyperframeStepSlices(layer, duration) : [];
                const bodyHtml = stepSlices.length
                    ? `<span class="shot-tl-hf-steps">${stepSlices.map((s) => {
                        const curCls = time >= s.absStart - 1e-6 && time < s.absEnd - 1e-6 ? ' is-current-step' : '';
                        const actCls = layer.id === selectedLayerId && selectedStepIndex === s.idx ? ' is-active-step' : '';
                        const tip = `Step ${s.idx + 1}: ${s.title}${s.body ? ' - ' + s.body : ''} (${clockAt(s.absStart)} to ${clockAt(s.absEnd)})`;
                        return `<button type="button" class="shot-tl-hf-step${curCls}${actCls}" data-tl-hf-step-layer="${esc(layer.id)}" data-tl-hf-step-idx="${s.idx}" data-tl-hf-step-start="${s.absStart}" data-tl-hf-step-end="${s.absEnd}" style="left:${s.leftPct}%;width:${s.widthPct}%" title="${esc(tip)}"><span>${esc(s.title)}</span></button>`;
                    }).join('')}</span>`
                    : `<span class="shot-tl-layer-main"><span class="shot-tl-layer-label">${esc(label)}</span>${fxBadgeHtml}</span>`;
                return `<div class="shot-tl-overlay-clip is-kind-${esc(kind)}${stepSlices.length ? ' has-steps' : ''}${inPct > 0 || outPct > 0 ? ' has-fx' : ''}${sel}" tabindex="0" role="button" aria-label="${esc(`${label} layer, ${start.toFixed(1)}s to ${end.toFixed(1)}s`)}" data-tl-layer-move="${esc(layer.id)}" style="left:${pct(start)};width:${pct(duration)}" title="${esc(`${label}${animInfo} (${start.toFixed(2)}s-${end.toFixed(2)}s) - Click to inspect, double-click to edit, drag to move`)}">
                        ${fxInHtml}
                        ${fxOutHtml}
                        <span class="shot-tl-handle shot-tl-handle-l" data-tl-layer-trim="l" data-tl-layer-trim-id="${esc(layer.id)}" title="Trim layer start"></span>
                        ${bodyHtml}
                        <span class="shot-tl-handle shot-tl-handle-r" data-tl-layer-trim="r" data-tl-layer-trim-id="${esc(layer.id)}" title="Trim layer duration"></span>
                    </div>
                `;
            }).join('')}</div>`).join('');
        }
        const audioRow = $('[data-tl-audio]');
        if (audioRow) {
            const showLegacyRow = Boolean(currentAudio?.url) || (!audioLayerList.length && !hasShotVideoAudio);
            audioRow.hidden = !showLegacyRow;
            if (currentAudio?.url) {
                const aLen = audioDur || targetSec || contentEnd || 1;
                audioRow.innerHTML = `<div class="shot-tl-audio-clip" style="left:0%;width:${pct(aLen)}" title="Right-click to replace or remove audio"><span>&#9835; ${esc(currentAudio.name || 'Audio track')}${audioDur ? ` (${audioDur.toFixed(2)}s)` : ''}</span></div>`;
            } else if (showLegacyRow) {
                audioRow.innerHTML = `<button type="button" class="shot-tl-audio-empty" data-tl-attach-audio>+ Attach audio track (MP3 / WAV)</button>`;
            } else {
                audioRow.innerHTML = '';
            }
        }
        const genAudioRows = $('[data-tl-gen-audio]');
        if (genAudioRows) {
            genAudioRows.innerHTML = audioLayerList.map(row => `<div class="shot-tl-row shot-tl-audio">${row.map((layer) => {
                const { start, end, duration } = audioSpan(layer);
                const title = layer.name || 'Audio stem';
                const volPct = layer.volume != null ? Math.round(Number(layer.volume) * 100) : 100;
                const effMuted = isAudioEffectiveMuted(layer);
                const badge = layer.muted ? ' [muted]' : (soloAudioId === layer.id ? ' [solo]' : (volPct !== 100 ? ` · ${volPct}%` : ''));
                const sel = (layer.id === selectedAudioId || layer.id === selectedLayerId) ? ' is-selected' : '';
                const waveEntry = ensureWaveform(layer);
                const waveHtml = waveEntry ? waveformSvgHtml(waveEntry, layer) : '';
                return `<div class="shot-tl-audio-clip shot-tl-gen-audio-clip${waveHtml ? ' has-waveform' : ''}${sel}${effMuted ? ' is-muted' : ''}" tabindex="0" role="button" aria-label="${esc(`${title} audio, ${start.toFixed(1)}s to ${end.toFixed(1)}s`)}" data-tl-gen-audio-id="${esc(layer.id)}" data-tl-layer-move="${esc(layer.id)}" style="left:${pct(start)};width:${pct(duration)}" title="${esc(`${title}: ${start.toFixed(2)}s-${end.toFixed(2)}s (Double-click to edit)`)}">
                        ${waveHtml}
                        <span class="shot-tl-handle shot-tl-handle-l" data-tl-layer-trim="l" data-tl-layer-trim-id="${esc(layer.id)}" title="Trim audio start"></span>
                        <span class="shot-tl-layer-label">&#9835; ${esc(title)}${esc(badge)} · ${start.toFixed(2)}-${end.toFixed(2)}s</span>
                        <span class="shot-tl-handle shot-tl-handle-r" data-tl-layer-trim="r" data-tl-layer-trim-id="${esc(layer.id)}" title="Trim audio end"></span>
                    </div>
                `;
            }).join('')}</div>`).join('');
        }
        const hasAudio = Boolean(currentAudio?.url || genAudio.size || hasShotVideoAudio || finalInfo?.url);
        const muteBtn = $('[data-tl-mute]');
        const muteDivider = $('[data-tl-mute-divider]');
        if (muteBtn) muteBtn.hidden = !hasAudio;
        if (muteDivider) muteDivider.hidden = !hasAudio;
        markersLayer.innerHTML = markers.map((m) => `<button type="button" class="shot-tl-marker" data-tl-marker-id="${esc(m.id)}" style="left:${pct(m.time)}" title="${esc(m.title || 'Beat marker')} (${formatTimelineSnapTime(m.time)}) - Right-click for options"><span></span></button>`).join('')
            + qaPins.map((p) => `<button type="button" class="shot-tl-qa-pin is-${esc(p.severity || 'warn')}" data-tl-qa-pin="${esc(p.id)}" style="left:${pct(Number(p.time_s || 0))}" title="${esc(p.message || 'QA defect')} - Click to inspect or patch"><span></span></button>`).join('');
        markersLayer.querySelectorAll('[data-tl-qa-pin]').forEach((btn) => {
            btn.addEventListener('click', (ev) => {
                ev.stopPropagation();
                const pin = qaPins.find((x) => x.id === btn.dataset.tlQaPin);
                if (!pin) return;
                if (playing) stop();
                seek(Number(pin.time_s || 0));
                if (finalInfo?.url) setPreviewMode('final');
                onQaPinClick?.(pin);
            });
        });
        if (scenesLayer) {
            const spans = computeSceneSpans(scenesList, clips);
            scenesLayer.hidden = spans.length === 0;
            scenesLayer.innerHTML = spans.map((s) => `<button type="button" class="shot-tl-scene" data-tl-scene-id="${esc(s.id)}" data-color="${esc(s.color || 'orange')}" style="left:${pct(s.start)};width:${pct(s.duration)}" title="${esc(`${s.title} · ${s.clipCount} shot(s) · ${s.duration.toFixed(1)}s`)}"><span class="shot-tl-scene-title">${esc(s.title)}</span><span class="shot-tl-scene-dur">${s.duration.toFixed(1)}s</span></button>`).join('');
        }
        if (trackLabels) {
            const labelItems = [
                { cls: 'is-ruler', label: 'Time' },
                ...(scenesLayer && !scenesLayer.hidden ? [{ cls: 'is-scenes', label: 'Chapters' }] : []),
                { cls: 'is-frames', label: 'Video' },
                { cls: 'is-captions', label: 'Shots' },
                ...layerRows.map(([l]) => ({
                    cls: 'is-overlay',
                    label: l.lane || (l.kind === 'hyperframe' ? 'HyperFrame' : l.kind === 'captions' ? 'Captions' : l.kind || 'Layer'),
                })),
                ...(audioRow && !audioRow.hidden ? [{ cls: 'is-audio', label: 'Audio' }] : []),
                ...audioLayerList.map(([l]) => {
                    const soloLayer = soloAudioId ? layers.find((x) => x.id === soloAudioId) : null;
                    return {
                        cls: 'is-audio',
                        label: l.lane || (l.stem === 'music' ? 'Music' : l.stem === 'voice' ? 'Voice' : 'Audio'),
                        audioId: l.id,
                        muted: Boolean(l.muted),
                        solo: Boolean(soloLayer && sameTrack(l, soloLayer)),
                    };
                }),
            ];
            trackLabels.innerHTML = labelItems.map((it) => {
                if (!it.audioId) return `<div class="shot-tl-lbl ${it.cls}" title="${esc(it.label)}">${esc(it.label)}</div>`;
                return `<div class="shot-tl-lbl ${it.cls}" title="${esc(it.label)}">
                    <span class="shot-tl-lbl-text">${esc(it.label)}</span>
                    <span class="shot-tl-lbl-btns">
                        <button type="button" class="shot-tl-lbl-btn${it.muted ? ' is-on' : ''}" data-lbl-mute="${esc(it.audioId)}" aria-label="${esc(`Mute ${it.label} track`)}" aria-pressed="${it.muted}" title="Mute track">M</button>
                        <button type="button" class="shot-tl-lbl-btn${it.solo ? ' is-solo' : ''}" data-lbl-solo="${esc(it.audioId)}" aria-label="${esc(`Solo ${it.label} track`)}" aria-pressed="${it.solo}" title="Solo track">S</button>
                    </span>
                </div>`;
            }).join('');
        }
        playhead.setAttribute('aria-valuemax', String(Math.round(total * FPS)));
    };

    const refreshScaleAndRender = () => {
        contentEnd = clips.length ? Math.max(...clips.map((c) => c.end)) : 0;
        total = Math.max(contentEnd, 1 / FPS);
        projectDuration = getTimelineProjectDuration(effectiveEnd());
        minZoom = minZoomFor(projectDuration);
        renderTracks();
        applyZoom(Math.max(minZoom, zoom), time);
        paint();
    };

    const drawRuler = () => {
        const w = track.clientWidth || 1;
        const pxPerSec = w / Math.max(0.1, projectDuration);
        const visibleW = Math.max(100, (scroll.clientWidth || w) - LABEL_W);
        const visibleStart = (scroll.scrollLeft / w) * projectDuration;
        const visibleEnd = ((scroll.scrollLeft + visibleW) / w) * projectDuration;
        ruler.innerHTML = getTimelineRulerTicks(projectDuration, zoom, visibleStart, visibleEnd, { minimumMajorStep: 48 / pxPerSec })
            .map((t) => `<span class="shot-tl-tick${t.isMajor ? ' is-major' : ''}" style="left:${t.left}%">${esc(t.label)}</span>`).join('');
    };

    const applyZoom = (next, anchorTime = time) => {
        const anchorX = (anchorTime / projectDuration) * track.clientWidth - scroll.scrollLeft;
        zoom = Math.max(minZoom, clampTimelineZoom(next));
        const baseW = Math.max(200, (scroll.clientWidth || 600) - LABEL_W);
        track.style.width = `${Math.round(baseW * getTimelineTrackWidthPercent(projectDuration, zoom) / 100)}px`;
        scroll.scrollLeft = Math.max(0, (anchorTime / projectDuration) * track.clientWidth - anchorX);
        $('[data-tl-zoom]').textContent = getTimelineZoomLabel(zoom);
        $('[data-tl-zoom-out]').disabled = zoom <= minZoom + 1e-6;
        $('[data-tl-zoom-in]').disabled = zoom >= TIMELINE_MAX_ZOOM - 1e-6;
        drawRuler();
    };

    const keepPlayheadVisible = () => {
        const viewW = Math.max(100, scroll.clientWidth - LABEL_W);
        const x = (time / projectDuration) * track.clientWidth;
        if (x < scroll.scrollLeft || x > scroll.scrollLeft + viewW - 24) scroll.scrollLeft = Math.max(0, x - viewW * 0.25);
    };

    let mediaState = {
        items: Array.isArray(projectMedia?.items) ? projectMedia.items : [],
        hyperframes: Array.isArray(projectMedia?.hyperframes) ? projectMedia.hyperframes : [],
    };
    let activeClipVideoUrl = '';
    let clipVideoFailed = false;
    if (clipVideo) {
        clipVideo.addEventListener('error', () => {
            clipVideoFailed = true;
            stop();
            clipVideo.hidden = true;
            paint();
        });
    }

    const seekHyperframeIframe = (iframe, localT) => {
        let handled = false;
        try {
            const win = iframe.contentWindow;
            if (win) {
                const timelines = win.__timelines;
                if (timelines && typeof timelines === 'object') {
                    const tlObj = timelines.main || Object.values(timelines)[0];
                    if (tlObj && typeof tlObj.seek === 'function') {
                        tlObj.pause?.();
                        tlObj.seek(localT);
                        handled = true;
                    }
                }
            }
        } catch (e) {
            // sandboxed iframe (allow-scripts, no allow-same-origin): fall back to postMessage
        }
        if (!handled) {
            try { iframe.contentWindow?.postMessage({ type: 'hf-seek', time: localT }, '*'); } catch {}
        }
    };
    const hyperframeDims = (layer) => {
        if (!layer) return [1280, 800];
        const slug = layer.composition_slug || layer.slug || '';
        const meta = (mediaState.hyperframes || []).find((h) => h && h.slug === slug);
        const w = Number(layer.canvas_width) || Number(meta?.width) || Number(meta?.canvas_width) || 1280;
        const h = Number(layer.canvas_height) || Number(meta?.height) || Number(meta?.canvas_height) || 800;
        return [w, h];
    };

    let stageDrag = null;
    const commitLayers = () => {
        attachGenAudio();
        refreshScaleAndRender();
        onLayersChange?.(layers);
    };

    // Media bin: browse, preview, import, and add project media to compatible tracks.
    const binEl = $('[data-tl-bin]');
    const binListEl = $('[data-tl-bin-list]');
    const binPreviewEl = $('[data-tl-bin-preview]');
    const binStatusEl = $('[data-tl-bin-status]');
    const binHintEl = $('[data-tl-bin-hint]');
    const binFiltersEl = $('[data-tl-bin-filters]');
    const binImportBtn = $('[data-tl-bin-import]');
    const binFileInput = $('[data-tl-bin-file]');
    let binFilter = 'all';
    let binSelectedKey = null;
    let binUploading = false;
    let binError = '';
    let binNotice = '';
    let binNoticeTimer = null;
    const binWaveforms = new Map();
    const binItems = () => (Array.isArray(mediaState.items) ? mediaState.items : [])
        .map((item, index) => normalizeMediaItem(item, index))
        .filter(Boolean);
    const findBinItem = (key) => binItems().find((item) => String(item.key) === String(key)) || null;
    const binTrackName = (item) => {
        const track = compatibleTracksForKind(item?.kind || '')[0];
        return track ? (track.id === 'audio' ? 'Audio' : 'Overlay') : '';
    };
    const applyBinWaveforms = () => {
        if (!el) return;
        el.querySelectorAll('[data-tl-bin-wave]').forEach((slot) => {
            const key = slot.getAttribute('data-tl-bin-wave');
            const entry = binWaveforms.get(key);
            if (entry?.status === 'ready') {
                const svg = waveformSvgFromPeaks(entry.peaks, { className: 'shot-tl-bin-wave-svg' });
                slot.innerHTML = svg || '<span class="shot-tl-bin-wave-err">No waveform</span>';
            } else if (entry?.status === 'error') {
                slot.innerHTML = '<span class="shot-tl-bin-wave-err">No waveform</span>';
            } else {
                slot.innerHTML = '<span class="shot-tl-bin-wave-loading">Loading waveform...</span>';
            }
        });
    };
    const ensureBinWaveform = (item) => {
        if (!item || item.kind !== 'audio' || binWaveforms.has(item.key)) return;
        const rel = item.rel_path || item.url;
        if (!resolveWaveformUrl || !rel) {
            binWaveforms.set(item.key, { status: 'error' });
            return;
        }
        const url = resolveWaveformUrl(rel);
        if (!url) {
            binWaveforms.set(item.key, { status: 'error' });
            return;
        }
        binWaveforms.set(item.key, { status: 'loading' });
        fetch(url, { credentials: 'same-origin' })
            .then((res) => (res.ok ? res.json() : null))
            .then((data) => {
                if (!el.isConnected) return;
                if (!Array.isArray(data?.peaks) || !data.peaks.length) {
                    binWaveforms.set(item.key, { status: 'error' });
                } else {
                    binWaveforms.set(item.key, { status: 'ready', peaks: data.peaks, duration_s: Number(data.duration_s) || 0 });
                }
                applyBinWaveforms();
            })
            .catch(() => {
                if (!el.isConnected) return;
                binWaveforms.set(item.key, { status: 'error' });
                applyBinWaveforms();
            });
    };
    const binThumbHtml = (item) => {
        const thumbKind = thumbnailKindFor(item.kind);
        const source = mediaSrcFor(item.rel_path || item.url);
        if (thumbKind === 'image') return `<img src="${esc(source)}" alt="" loading="lazy" draggable="false">`;
        if (thumbKind === 'video') return `<video src="${esc(source)}" muted playsinline preload="metadata" tabindex="-1" aria-hidden="true" data-tl-bin-video-thumb></video>`;
        if (thumbKind === 'waveform') return `<span class="shot-tl-bin-wave" data-tl-bin-wave="${esc(item.key)}"></span>`;
        return `<span class="shot-tl-bin-badge">${esc(item.kindLabel)}</span>`;
    };
    const renderBinStatus = () => {
        if (!binStatusEl) return;
        const text = binError || (binUploading ? 'Uploading media...' : binNotice);
        if (!text) {
            binStatusEl.hidden = true;
            binStatusEl.className = 'shot-tl-bin-status';
            binStatusEl.innerHTML = '';
        } else {
            binStatusEl.hidden = false;
            const kind = binError ? 'is-error' : binUploading ? 'is-loading' : 'is-notice';
            binStatusEl.className = `shot-tl-bin-status ${kind}`;
            binStatusEl.setAttribute('role', binError ? 'alert' : 'status');
            if (binError) {
                binStatusEl.innerHTML = `<span>${esc(binError)}</span><button type="button" class="shot-tl-bin-status-btn" data-tl-bin-dismiss aria-label="Dismiss import error">Dismiss</button>`;
            } else {
                binStatusEl.innerHTML = `${binUploading ? '<span class="shot-tl-bin-spinner" aria-hidden="true"></span>' : ''}<span>${esc(text)}</span>`;
            }
        }
        if (binImportBtn) {
            binImportBtn.disabled = binUploading || !onUploadMedia;
            binImportBtn.title = !onUploadMedia ? 'Import is unavailable in this workspace' : 'Import media files';
        }
        if (binEl) binEl.setAttribute('aria-busy', String(binUploading));
    };
    const showBinNotice = (text) => {
        binNotice = text;
        binError = '';
        renderBinStatus();
        if (binNoticeTimer) clearTimeout(binNoticeTimer);
        binNoticeTimer = setTimeout(() => {
            if (binNotice !== text) return;
            binNotice = '';
            renderBinStatus();
        }, 2600);
    };
    const renderBinPreview = () => {
        if (!binPreviewEl) return;
        const item = findBinItem(binSelectedKey);
        if (!item) {
            binPreviewEl.hidden = true;
            binPreviewEl.innerHTML = '';
            return;
        }
        binPreviewEl.hidden = false;
        const source = mediaSrcFor(item.rel_path || item.url);
        const trackName = binTrackName(item);
        const addable = Boolean(trackName);
        let media = '<p class="shot-tl-bin-preview-note">Preview is not available for this file type.</p>';
        if (item.kind === 'image' || item.kind === 'svg') {
            media = `<img class="shot-tl-bin-preview-media" src="${esc(source)}" alt="${esc(item.name)}" draggable="false">`;
        } else if (item.kind === 'video') {
            media = `<video class="shot-tl-bin-preview-media" src="${esc(source)}" controls playsinline muted preload="metadata"></video>`;
        } else if (item.kind === 'audio') {
            media = `<audio class="shot-tl-bin-preview-audio" src="${esc(source)}" controls preload="metadata"></audio><span class="shot-tl-bin-wave shot-tl-bin-preview-wave" data-tl-bin-wave="${esc(item.key)}"></span>`;
        }
        binPreviewEl.innerHTML = `<div class="shot-tl-bin-preview-head"><strong class="shot-tl-bin-preview-name">${esc(item.name)}</strong><span class="shot-tl-bin-preview-kind">${esc(item.kindLabel)}${item.sizeLabel ? ` · ${esc(item.sizeLabel)}` : ''}</span></div>
            <div class="shot-tl-bin-preview-body">${media}</div>
            <button type="button" class="shot-tl-bin-preview-add" data-tl-bin-preview-add="${esc(item.key)}"${addable ? '' : ' disabled aria-disabled="true"'} title="${esc(addable ? `Add to ${trackName} track at playhead` : 'No compatible timeline track for this file type')}">${addable ? `Add to ${esc(trackName)} track` : 'No compatible track'}</button>`;
        applyBinWaveforms();
        if (item.kind === 'audio') ensureBinWaveform(item);
    };
    const renderBin = ({ focusSelectKey = null } = {}) => {
        if (!binEl) return;
        const items = binItems();
        binFiltersEl?.querySelectorAll('[data-tl-bin-filter]').forEach((btn) => {
            const active = btn.getAttribute('data-tl-bin-filter') === binFilter;
            btn.classList.toggle('is-active', active);
            btn.setAttribute('aria-pressed', String(active));
        });
        const visible = items.filter((item) => mediaItemMatchesFilter(item, binFilter));
        if (binSelectedKey && !visible.some((item) => String(item.key) === String(binSelectedKey))) binSelectedKey = null;
        if (!binSelectedKey && visible.length) binSelectedKey = String(visible[0].key);
        if (binListEl) {
            binListEl.innerHTML = visible.map((item) => {
                const key = String(item.key);
                const selected = key === String(binSelectedKey);
                const trackName = binTrackName(item);
                const addable = Boolean(trackName);
                const meta = [item.kindLabel, item.sizeLabel].filter(Boolean).join(' · ');
                return `<div class="shot-tl-bin-card${selected ? ' is-selected' : ''}" role="listitem" data-tl-bin-key="${esc(key)}" draggable="true">
                    <button type="button" class="shot-tl-bin-select" data-tl-bin-select="${esc(key)}" aria-pressed="${selected}" aria-label="${esc(`${item.name}, ${item.kindLabel}${item.sizeLabel ? `, ${item.sizeLabel}` : ''}`)}" title="${esc(item.name)}">
                        <span class="shot-tl-bin-thumb is-kind-${esc(item.kind)}">${binThumbHtml(item)}</span>
                        <span class="shot-tl-bin-meta"><span class="shot-tl-bin-name">${esc(item.name)}</span><span class="shot-tl-bin-sub">${esc(meta)}</span></span>
                    </button>
                    <button type="button" class="shot-tl-bin-add" data-tl-bin-add="${esc(key)}"${addable ? '' : ' disabled aria-disabled="true"'} aria-label="${esc(addable ? `Add ${item.name} to ${trackName} track` : `${item.name} has no compatible timeline track`)}" title="${esc(addable ? `Add to ${trackName} track at playhead` : 'No compatible timeline track for this file type')}">${addable ? `+ ${esc(trackName)}` : 'No track'}</button>
                </div>`;
            }).join('');
        }
        if (binHintEl) {
            if (!items.length) {
                binHintEl.hidden = false;
                binHintEl.textContent = 'No media yet. Import images, video, or audio, or drop files here.';
            } else if (!visible.length) {
                binHintEl.hidden = false;
                binHintEl.textContent = `No ${binFilter} files match this filter.`;
            } else {
                binHintEl.hidden = true;
                binHintEl.textContent = '';
            }
        }
        binListEl?.querySelectorAll('[data-tl-bin-video-thumb]').forEach((video) => {
            if (video.dataset.tlBound) return;
            video.dataset.tlBound = '1';
            const seekThumb = () => {
                try { video.currentTime = Math.min(0.1, Math.max(0, (Number(video.duration) || 1) / 2)); } catch {}
            };
            video.addEventListener('loadedmetadata', seekThumb, { once: true });
            if (video.readyState >= 1) seekThumb();
        });
        renderBinPreview();
        applyBinWaveforms();
        visible.filter((item) => item.kind === 'audio').forEach(ensureBinWaveform);
        renderBinStatus();
        if (focusSelectKey) {
            [...(binListEl?.querySelectorAll('[data-tl-bin-select]') || [])]
                .find((btn) => btn.getAttribute('data-tl-bin-select') === String(focusSelectKey))?.focus({ preventScroll: true });
        }
    };
    const addMediaItemToTimeline = (item, { start = time, track = null } = {}) => {
        if (!item) return false;
        const tracks = compatibleTracksForKind(item.kind);
        if (!tracks.length) return false;
        const chosen = track ? tracks.find((entry) => entry.id === track) : tracks[0];
        if (!chosen) return false;
        const waveform = binWaveforms.get(item.key);
        const duration = defaultMediaDuration(item.kind, {
            total: projectDuration,
            waveformDuration: waveform?.duration_s || 0,
        });
        const layer = buildMediaLayer(item, {
            id: `media-${chosen.id}-${Date.now().toString(36)}-${Math.floor(Math.random() * 1e6).toString(36)}`,
            start: Math.max(0, Number(start) || 0),
            duration,
            track: chosen.id,
        });
        if (!layer) return false;
        pushUndo();
        layers.push(layer);
        selectedLayerId = layer.id;
        if (chosen.id === 'audio') selectedAudioId = layer.id;
        commitLayers();
        showBinNotice(`Added ${item.name} to ${chosen.id === 'audio' ? 'Audio' : 'Overlay'} track.`);
        onMediaAdded?.(layer);
        return true;
    };
    const uploadBinFiles = async (files) => {
        const list = Array.from(files || []);
        if (!list.length || binUploading) return;
        if (!onUploadMedia) {
            binError = 'Import is unavailable in this workspace.';
            renderBinStatus();
            return;
        }
        binUploading = true;
        binError = '';
        binNotice = '';
        renderBinStatus();
        try {
            for (const file of list) {
                const uploaded = await onUploadMedia(file, uploadCategoryFor(file?.name || file?.type || ''));
                if (!uploaded) throw new Error(`Could not import ${file?.name || 'media'}.`);
            }
            binNotice = `Imported ${list.length} file${list.length === 1 ? '' : 's'}.`;
        } catch (err) {
            binError = err?.message || 'Could not import media.';
        } finally {
            binUploading = false;
            renderBin();
        }
    };
    if (binFiltersEl) {
        binFiltersEl.innerHTML = BIN_FILTERS.map((filter) => `<button type="button" class="shot-tl-bin-filter${filter.id === binFilter ? ' is-active' : ''}" data-tl-bin-filter="${esc(filter.id)}" aria-pressed="${filter.id === binFilter}">${esc(filter.label)}</button>`).join('');
    }
    binEl?.addEventListener('click', (ev) => {
        const importBtn = ev.target.closest('[data-tl-bin-import]');
        if (importBtn) { ev.stopPropagation(); if (!binUploading) binFileInput?.click(); return; }
        const dismissBtn = ev.target.closest('[data-tl-bin-dismiss]');
        if (dismissBtn) { binError = ''; renderBinStatus(); return; }
        const filterBtn = ev.target.closest('[data-tl-bin-filter]');
        if (filterBtn) { binFilter = filterBtn.getAttribute('data-tl-bin-filter') || 'all'; renderBin(); return; }
        const selectBtn = ev.target.closest('[data-tl-bin-select]');
        if (selectBtn) { binSelectedKey = selectBtn.getAttribute('data-tl-bin-select'); renderBin({ focusSelectKey: binSelectedKey }); return; }
        const addBtn = ev.target.closest('[data-tl-bin-add]');
        if (addBtn) { if (addBtn.disabled) return; const item = findBinItem(addBtn.getAttribute('data-tl-bin-add')); if (item) addMediaItemToTimeline(item); return; }
        const previewAdd = ev.target.closest('[data-tl-bin-preview-add]');
        if (previewAdd) { if (previewAdd.disabled) return; const item = findBinItem(previewAdd.getAttribute('data-tl-bin-preview-add')); if (item) addMediaItemToTimeline(item); return; }
    });
    binFileInput?.addEventListener('change', () => {
        const files = Array.from(binFileInput.files || []);
        binFileInput.value = '';
        uploadBinFiles(files);
    });
    binEl?.addEventListener('dragover', (ev) => {
        const types = Array.from(ev.dataTransfer?.types || []);
        if (!types.includes('Files') && !types.includes('text/plain')) return;
        ev.preventDefault();
        binEl.classList.add('is-drag-over');
    });
    binEl?.addEventListener('dragleave', (ev) => {
        if (!binEl.contains(ev.relatedTarget)) binEl.classList.remove('is-drag-over');
    });
    binEl?.addEventListener('drop', (ev) => {
        ev.preventDefault();
        binEl.classList.remove('is-drag-over');
        const files = Array.from(ev.dataTransfer?.files || []);
        if (files.length) uploadBinFiles(files);
    });
    binListEl?.addEventListener('dragstart', (ev) => {
        const card = ev.target.closest?.('[data-tl-bin-key]');
        if (!card) return;
        ev.dataTransfer?.setData('text/plain', card.getAttribute('data-tl-bin-key') || '');
        if (ev.dataTransfer) ev.dataTransfer.effectAllowed = 'copy';
        card.classList.add('is-dragging');
    });
    binListEl?.addEventListener('dragend', (ev) => {
        ev.target.closest?.('[data-tl-bin-key]')?.classList.remove('is-dragging');
    });
    scroll.addEventListener('dragover', (ev) => {
        if (!Array.from(ev.dataTransfer?.types || []).includes('text/plain')) return;
        ev.preventDefault();
        scroll.classList.add('is-drag-over');
    });
    scroll.addEventListener('dragleave', (ev) => {
        if (!scroll.contains(ev.relatedTarget)) scroll.classList.remove('is-drag-over');
    });
    scroll.addEventListener('drop', (ev) => {
        const key = ev.dataTransfer?.getData('text/plain');
        const item = key ? findBinItem(key) : null;
        scroll.classList.remove('is-drag-over');
        if (!item) return;
        ev.preventDefault();
        const rect = track.getBoundingClientRect();
        const x = ev.clientX - rect.left;
        const dropTime = Math.max(0, Math.min(total, (x / Math.max(1, rect.width)) * projectDuration));
        addMediaItemToTimeline(item, { start: round2(dropTime) });
    });

    const applySnapshot = (snap) => {
        if (!snap) return;
        const clipEdits = [];
        snap.clips.forEach((sc, i) => {
            if (!clips[i]) return;
            if (Math.abs(clips[i].start - sc.start) >= 0.005 || Math.abs(clips[i].end - sc.end) >= 0.005) {
                clips[i].start = sc.start;
                clips[i].end = sc.end;
                clips[i].duration = sc.duration;
                clipEdits.push({
                    board: clips[i].board,
                    node: clips[i].node,
                    start_s: round2(Math.max(0, sc.start - (clips[i].boardOffset || 0))),
                    end_s: round2(Math.max(MIN_CLIP_SECONDS, sc.end - (clips[i].boardOffset || 0))),
                });
            }
        });
        const markersChanged = JSON.stringify(markers) !== JSON.stringify(snap.markers);
        layers = cloneVal(snap.layers);
        markers = normalizeTimelineMarkers(cloneVal(snap.markers));
        attachGenAudio();
        refreshScaleAndRender();
        syncGenAudio();
        if (clipEdits.length) onUpdateClips?.(clipEdits);
        onLayersChange?.(layers);
        if (markersChanged) onMarkersChange?.(markers);
    };
    const undo = () => {
        if (!undoStack.length) return false;
        redoStack.push(snapshotState());
        applySnapshot(undoStack.pop());
        return true;
    };
    const redo = () => {
        if (!redoStack.length) return false;
        undoStack.push(snapshotState());
        applySnapshot(redoStack.pop());
        return true;
    };

    const extraLayerMenuActions = () => [
        ...(onAiSuggestLayers ? [{ label: 'AI suggest layers...', action: () => onAiSuggestLayers({ addLayers: (list) => { if (!list?.length) return; pushUndo(); layers.push(...list); commitLayers(); }, seekTo: (t) => seek(t) }) }] : []),
        ...(onContinuityQa ? [{ label: 'Continuity QA...', action: () => onContinuityQa({ seekTo: (t) => seek(t) }) }] : []),
        ...(onBrandKit ? [{ label: 'Brand kit...', action: () => onBrandKit() }] : []),
    ];

    const stageGuideX = $('[data-tl-stage-guide-x]');
    const stageGuideY = $('[data-tl-stage-guide-y]');
    const setStageGuides = (gx, gy) => {
        if (stageGuideX) {
            stageGuideX.hidden = gx == null;
            if (gx != null) stageGuideX.style.left = `${gx}%`;
        }
        if (stageGuideY) {
            stageGuideY.hidden = gy == null;
            if (gy != null) stageGuideY.style.top = `${gy}%`;
        }
    };

    const review = async (layer, at, instruction = '') => {
        stop();
        const snapshot = JSON.stringify(layers);
        const cues = isCaptionLayer(layer)
            ? parseVttCues(await (await fetch(mediaSrcFor(layer.media_path))).text()) : [];
        if (isCaptionLayer(layer) && !cues.length) throw Error('No captions found.');
        reviewSelection({layer, time: at, instruction, cues, request: onPreviewEdit, upload: onUploadMedia,
            onApplied: () => $("[data-tl-play]")?.focus({preventScroll:true}),
            apply: async parts => {
                if (!el.isConnected || JSON.stringify(layers) !== snapshot) throw Error('Timeline changed. Open a fresh preview.');
                const next = layers.flatMap(l => l === layer ? parts : [l]);
                await onApplyEdit(next);
                pushUndo();
                layers = next;
                attachGenAudio();
                refreshScaleAndRender();
                syncGenAudio();
            },
        });
    };
    const openEditorForLayer = (layer, opener = el) => {
        openLayerEditor({
            opener,
            layer,
            totalDuration: total,
            playheadTime: time,
            projectMedia: mediaState,
            onUploadMedia,
            onRenderBlender3d,
            onCreateHyperframe: async (spec) => {
                const created = await onCreateHyperframe?.(spec);
                if (created?.slug) {
                    mediaState = {
                        ...mediaState,
                        hyperframes: [...mediaState.hyperframes.filter((h) => h.slug !== created.slug), created],
                    };
                }
                return created;
            },
            onSave: (saved) => {
                pushUndo();
                const idx = layers.findIndex((l) => l.id === saved.id);
                if (idx >= 0) layers[idx] = saved;
                else layers.push(saved);
                selectedLayerId = saved.id;
                if (isAudioLayer(saved)) selectedAudioId = saved.id;
                commitLayers();
            },
            onDelete: (target) => {
                pushUndo();
                layers = layers.filter((l) => l.id !== target.id);
                if (selectedLayerId === target.id) selectedLayerId = null;
                if (selectedAudioId === target.id) selectedAudioId = null;
                commitLayers();
            },
        });
    };

    const buildExportPayload = () => ({
        fps: FPS,
        width: (!clipVideo?.hidden && Number(clipVideo?.videoWidth)) || Number(frameImg?.naturalWidth) || 1280,
        height: (!clipVideo?.hidden && Number(clipVideo?.videoHeight)) || Number(frameImg?.naturalHeight) || 720,
        clips: clips.map((c, idx) => ({
            screen_key: c.node?.screenKey || c.node?.key,
            caption: c.caption || `Shot ${idx + 1}`,
            duration: round2(c.duration),
            media_path: c.media_path || '',
            source_start: Number(c.source_start) || 0,
            muted: Boolean(c.muted),
            volume: c.volume != null ? Number(c.volume) : 1,
            ...(Array.isArray(c.camera_keyframes) ? { camera_keyframes: c.camera_keyframes } : {}),
            end_hold: c.end_hold ?? DEFAULT_END_HOLD,
            note: c.note || '',
            frames: images[idx] || [],
        })),
        audio_layers: layers.filter(isAudioLayer),
        visual_layers: layers.filter((l) => !isAudioLayer(l)),
    });

    const triggerExportMp4 = () => {
        if (!onExportMp4) return;
        onExportMp4(buildExportPayload());
    };

    const ccButton = $('[data-tl-cc]');
    ccButton.onclick = () => {
        const enabled = ccButton.getAttribute('aria-pressed') !== 'true';
        ccButton.setAttribute('aria-pressed', String(enabled));
        ccButton.setAttribute('aria-label', enabled ? 'Hide captions' : 'Show captions');
        syncCaptions();
    };
    const syncCaptions = () => {
        ccButton.hidden = !layers.some(isCaptionLayer);
        if (ccButton.getAttribute('aria-pressed') !== 'true') {
            vttCaptionEl.hidden = true;
            return;
        }
        if (!vttCaptionEl) return;
        const captionLayers = layers.filter(isCaptionLayer);
        let activeCue = '';
        let pos = 'bottom';
        for (const layer of captionLayers) {
            const { start, end } = layerSpan(layer, total);
            if (time < start - 1e-6 || time >= end - 1e-6) continue;
            const cues = ensureVttLoaded(layer);
            const localT = time - start + (Number(layer.source_start) || 0);
            const hit = cues.find((c) => localT >= c.start && localT < c.end);
            if (hit) {
                activeCue = hit.text;
                pos = layer.position || 'bottom';
                break;
            }
        }
        vttCaptionEl.dataset.pos = pos;
        vttCaptionEl.textContent = activeCue;
        vttCaptionEl.hidden = !activeCue;
    };

    const fitStage = () => {
        const parent = stageOverlays.parentElement;
        const w = parent.clientWidth, h = Math.max(1, parent.clientHeight - 48);
        const vidAspect = !clipVideo.hidden && clipVideo.videoWidth ? clipVideo.videoWidth / clipVideo.videoHeight : 0;
        const imgAspect = !vidAspect && frameImg.naturalWidth ? frameImg.naturalWidth / frameImg.naturalHeight : 0;
        const aspect = vidAspect || imgAspect || 16 / 9;
        const width = Math.min(w, h * aspect), height = width / aspect;
        Object.assign(stageOverlays.style, {width: width + 'px', height: height + 'px',
            left: (w - width) / 2 + 'px', top: (h - height) / 2 + 'px'});
        stageOverlays.style.setProperty('--stage-scale', String(Math.max(0.2, width / 1280)));
    };
    clipVideo.addEventListener('loadedmetadata', () => { fitStage(); paint(); });
    frameImg.addEventListener('load', () => { fitStage(); paint(); });
    stageOverlays.addEventListener('pointerdown', (ev) => {
        if (stageLocked()) { ev.preventDefault(); ev.stopPropagation(); return; }
        if (ev.target === stageOverlays && selectedLayerId != null) {
            selectedLayerId = null;
            selectedStepIndex = null;
            renderTracks();
            syncStageOverlays();
        }
    });
    stageOverlays.addEventListener('click', (ev) => {
        if (stageLocked()) { ev.preventDefault(); ev.stopPropagation(); return; }
        const actionBtn = ev.target.closest('[data-stage-action]');
        if (!actionBtn) return;
        ev.stopPropagation();
        const lid = actionBtn.dataset.stageActionLayer;
        const target = layers.find((l) => String(l.id) === String(lid));
        if (!target) return;
        const act = actionBtn.dataset.stageAction;
        if (act === 'align') {
            const dir = actionBtn.dataset.align;
            const patch = {};
            if (dir === 'left') patch.x = 12;
            else if (dir === 'center') patch.x = 50;
            else if (dir === 'right') patch.x = 88;
            else if (dir === 'top') patch.y = 12;
            else if (dir === 'middle') patch.y = 50;
            else if (dir === 'bottom') patch.y = 88;
            patchLayer(target, patch);
        } else if (act === 'bold') {
            patchLayer(target, { font_weight: Number(target.font_weight) >= 700 ? 400 : 700 });
        } else if (act === 'italic') {
            patchLayer(target, { font_style: target.font_style === 'italic' ? 'normal' : 'italic' });
        } else if (act === 'ask') {
            onSelectLayer?.(target, { time });
            onAskLayer?.(target);
        } else if (act === 'edit') {
            if (playing && !stageLocked()) stop();
            openEditorForLayer(target, actionBtn);
        } else if (act === 'dup') {
            pushUndo();
            const copy = {
                ...target,
                id: `${target.kind || 'layer'}-${Date.now().toString(36)}`,
                name: `${target.name || target.title || 'Layer'} (copy)`,
                x: Math.min(92, (Number(target.x) || 50) + 3),
                y: Math.min(92, (Number(target.y) || 50) + 3),
            };
            layers.push(copy);
            selectedLayerId = copy.id;
            commitLayers();
        } else if (act === 'del') {
            pushUndo();
            layers = layers.filter((l) => String(l.id) !== String(target.id));
            if (selectedLayerId === target.id) selectedLayerId = null;
            if (selectedAudioId === target.id) selectedAudioId = null;
            commitLayers();
        }
    });
    stageOverlays.addEventListener('change', (ev) => {
        if (stageLocked()) return;
        const field = ev.target.dataset.stageField;
        if (!field) return;
        const layer = layers.find((l) => String(l.id) === String(ev.target.dataset.stageActionLayer));
        if (!layer) return;
        ev.stopPropagation();
        if (field === 'font_family') patchLayer(layer, { font_family: ev.target.value });
        else if (field === 'font_size') patchLayer(layer, { font_size: Math.max(12, Math.min(96, Number(ev.target.value) || 28)) });
        else patchLayer(layer, { [field]: Math.max(0, Math.min(3, Number(ev.target.value) || 0)) });
    });
    const syncStageOverlays = () => {
        if (!stageOverlays) return;
        const active = layers.filter((layer) => {
            if (layer.hidden || !isVisualLayer(layer)) return false;
            const { start, end } = layerSpan(layer, 2);
            return time >= start - 1e-6 && time < end - 1e-6;
        });
        const activeIds = new Set(active.map((l) => String(l.id)));
        for (const node of [...stageOverlays.children]) {
            if (node.dataset.stageLayerId && !activeIds.has(node.dataset.stageLayerId)) {
                node.querySelectorAll('video').forEach((v) => { try { v.pause(); v.removeAttribute('src'); v.load?.(); } catch {} });
                node.remove();
            }
        }
        for (const layer of active) {
            const idStr = String(layer.id);
            const { start, duration } = layerSpan(layer, 2);
            const localT = Math.max(0, time - start);
            const progress = Math.max(0, Math.min(1, localT / Math.max(0.05, duration)));
            let node = stageOverlays.querySelector(`[data-stage-layer-id="${CSS.escape(idStr)}"]`);
            const renderSig = JSON.stringify([
                layer.kind, layer.text, layer.title, layer.subtitle, layer.icon, layer.accent_color, layer.card_style,
                layer.svg, layer.html, layer.media_path, layer.url, layer.steps, layer.composition_slug || layer.slug,
                layer.webm_path, layer.mov_path, layer.export_media_path, layer.poster_path, layer.entity_kind, layer.camera_move, layer.blend_path, layer.lighting, layer.source_start,
                layer.font_size, layer.font_weight, layer.font_family, layer.font_style, layer.color, layer.bg_style, layer.animation, layer.exit_animation, layer.rotation, layer.fade_in, layer.fade_out,
            ]);
            if (!node) {
                node = document.createElement('div');
                node.className = `shot-tl-stage-overlay is-kind-${layer.kind || 'text'}`;
                node.dataset.stageLayerId = idStr;
                node.addEventListener('dblclick', (ev) => {
                    if (stageLocked()) { ev.preventDefault(); ev.stopPropagation(); return; }
                    ev.stopPropagation();
                    const cur = layers.find((x) => String(x.id) === idStr);
                    if (cur) openEditorForLayer(cur, node);
                });
                node.addEventListener('pointerdown', (ev) => {
                    if (stageLocked()) { ev.preventDefault(); ev.stopPropagation(); return; }
                    if (ev.button !== 0) return;
                    if (ev.target.closest('[data-stage-action]')) {
                        ev.stopPropagation();
                        return;
                    }
                    ev.stopPropagation();
                    const cur = layers.find((x) => String(x.id) === idStr);
                    if (!cur) return;
                    selectedLayerId = cur.id;
                    renderTracks();
                    scrollLayerIntoView(cur.id);
                    syncStageOverlays();
                    onSelectLayer?.(cur, { stepIndex: null, step: null, time });
                    const resizeDir = ev.target.closest('[data-stage-resize]')?.dataset.stageResize || '';
                    const rect = stageOverlays.getBoundingClientRect();
                    stageDrag = {
                        mode: resizeDir ? 'resize' : 'move',
                        resizeDir,
                        id: idStr,
                        pointerId: ev.pointerId,
                        startClientX: ev.clientX,
                        startClientY: ev.clientY,
                        origX: Number(cur.x ?? (cur.width_pct == null && cur.w != null ? 4 : 50)),
                        origY: Number(cur.y ?? (cur.width_pct == null && cur.h != null ? 6 : (cur.kind === 'text' ? 14 : 50))),
                        origW: Number(cur.width_pct ?? cur.w ?? (cur.kind === 'hyperframe' ? 92 : cur.kind === 'text' ? 84 : cur.kind === 'card' ? 24 : 38)),
                        origH: Number(cur.h ?? 88),
                        stageW: Math.max(1, rect.width),
                        stageH: Math.max(1, rect.height),
                        moved: false,
                        undonePushed: false,
                    };
                    node.setPointerCapture?.(ev.pointerId);
                });
                node.addEventListener('pointermove', (ev) => {
                    if (!stageDrag || stageDrag.id !== idStr || stageDrag.pointerId !== ev.pointerId) return;
                    const dxPct = ((ev.clientX - stageDrag.startClientX) / stageDrag.stageW) * 100;
                    const dyPct = ((ev.clientY - stageDrag.startClientY) / stageDrag.stageH) * 100;
                    const cur = layers.find((x) => String(x.id) === idStr);
                    if (!cur) return;
                    if (!stageDrag.moved && (Math.abs(dxPct) > 0.3 || Math.abs(dyPct) > 0.3)) {
                        stageDrag.moved = true;
                        if (!stageDrag.undonePushed) { pushUndo(); stageDrag.undonePushed = true; }
                    }
                    if (stageDrag.mode === 'resize') {
                        const signX = stageDrag.resizeDir.includes('w') ? -1 : 1;
                        const nextW = Math.round(Math.max(10, Math.min(100, stageDrag.origW + signX * dxPct * 1.4)) * 10) / 10;
                        if (cur.width_pct == null && cur.w != null) {
                            cur.w = nextW;
                            if (cur.h != null) {
                                const signY = stageDrag.resizeDir.includes('n') ? -1 : 1;
                                cur.h = Math.round(Math.max(12, Math.min(100, stageDrag.origH + signY * dyPct * 1.4)) * 10) / 10;
                            }
                        } else {
                            cur.width_pct = nextW;
                        }
                        syncStageOverlays();
                        return;
                    }
                    let nx = Math.max(2, Math.min(98, stageDrag.origX + dxPct));
                    let ny = Math.max(2, Math.min(98, stageDrag.origY + dyPct));
                    let gx = null;
                    let gy = null;
                    if (!ev.altKey) {
                        for (const target of [10, 50, 90]) {
                            if (Math.abs(nx - target) <= 2.2) { nx = target; gx = target; break; }
                        }
                        for (const target of [10, 50, 90]) {
                            if (Math.abs(ny - target) <= 2.2) { ny = target; gy = target; break; }
                        }
                    }
                    setStageGuides(gx, gy);
                    cur.x = Math.round(nx * 10) / 10;
                    cur.y = Math.round(ny * 10) / 10;
                    syncStageOverlays();
                });
                const finishStageDrag = (ev) => {
                    if (!stageDrag || stageDrag.id !== idStr || stageDrag.pointerId !== ev.pointerId) return;
                    setStageGuides(null, null);
                    const moved = stageDrag.moved;
                    stageDrag = null;
                    if (moved) onLayersChange?.(layers);
                };
                node.addEventListener('pointerup', finishStageDrag);
                node.addEventListener('pointercancel', finishStageDrag);
                stageOverlays.append(node);
            }
            if (node.dataset.renderSig !== renderSig) {
                node.dataset.renderSig = renderSig;
                node.className = `shot-tl-stage-overlay is-kind-${layer.kind || 'text'}${layer.id === selectedLayerId ? ' is-selected' : ''}`;
                const inner = document.createElement('div');
                inner.className = 'shot-tl-stage-inner';
                if (layer.kind === 'text') {
                    const bgStyle = layer.bg_style || 'pill';
                    const fs = Number(layer.font_size) || 28;
                    const fw = Number(layer.font_weight) || 700;
                    const fg = bgStyle === 'white-pill' ? '#161e4e' : (layer.color || '#ffffff');
                    const extraCls = bgStyle === 'bar' ? ' is-bar' : bgStyle === 'white-pill' ? ' is-white-pill' : bgStyle === 'transparent' ? ' is-transparent' : bgStyle === 'card' ? ' is-card' : '';
                    const family = layer.font_family ? `font-family:${layer.font_family};` : '';
                    const italic = layer.font_style === 'italic' ? 'font-style:italic;' : '';
                    inner.innerHTML = `<div class="shot-tl-stage-text${extraCls}" style="font-size:calc(${fs}px * var(--stage-scale, 1));font-weight:${fw};color:${esc(fg)};${family}${italic}">${bgStyle === 'bar' ? '' : esc(layer.text || '')}</div>`;
                } else if (layer.kind === 'card') {
                    inner.innerHTML = renderCardInnerHtml(layer);
                } else if (layer.kind === 'image') {
                    const src = mediaSrcFor(layer.media_path || layer.url);
                    const svgHtml = layer.svg ? sanitizeSvgOrHtml(layer.svg) : '';
                    inner.innerHTML = `${src ? `<img src="${esc(src)}" alt="${esc(layer.name || '')}" draggable="false">` : ''}${svgHtml}`;
                } else if (layer.kind === 'widget') {
                    inner.innerHTML = `<div class="shot-tl-stage-widget">${sanitizeSvgOrHtml(layer.html || '')}</div>`;
                } else if (layer.kind === 'hyperframe') {
                    const slug = layer.composition_slug || layer.slug || '';
                    const hfUrl = mediaSrcFor(`hyperframes/${slug}/index.html`);
                    const iframe = document.createElement('iframe');
                    iframe.className = 'shot-tl-hf-frame';
                    iframe.src = hfUrl;
                    iframe.title = layer.name || slug || 'HyperFrame';
                    iframe.setAttribute('sandbox', 'allow-scripts');
                    iframe.addEventListener('load', () => {
                        try {
                            const scheme = getComputedStyle(document.documentElement).colorScheme || 'dark';
                            iframe.style.colorScheme = scheme;
                        } catch {}
                        const cur = layers.find((x) => String(x.id) === idStr);
                        if (!cur) return;
                        if (cur.steps) {
                            try { iframe.contentWindow?.postMessage({ type: 'hf-steps', steps: cur.steps }, '*'); } catch {}
                        }
                        const { start: cs } = layerSpan(cur, 2);
                        seekHyperframeIframe(iframe, Math.max(0, (Number(cur.in_offset) || 0) + (time - cs)));
                    });
                    inner.replaceChildren(iframe);
                } else if (layer.kind === 'video') {
                    const vidSrc = mediaSrcFor(layer.media_path || layer.url || '');
                    if (vidSrc) {
                        const vid = document.createElement('video');
                        vid.className = 'shot-tl-stage-video';
                        vid.playsInline = true;
                        vid.muted = true;
                        vid.preload = 'metadata';
                        vid.src = vidSrc;
                        vid.setAttribute('aria-label', layer.name || 'Video overlay');
                        inner.replaceChildren(vid);
                    }
                } else if (layer.kind === 'blender_3d') {
                    const vidPath = layer.webm_path || layer.media_path || '';
                    if (vidPath) {
                        const vid = document.createElement('video');
                        vid.className = 'shot-tl-blender3d-video';
                        vid.playsInline = true;
                        vid.muted = true;
                        vid.preload = 'auto';
                        if (layer.poster_path) vid.poster = mediaSrcFor(layer.poster_path);
                        vid.src = mediaSrcFor(vidPath);
                        vid.setAttribute('aria-label', layer.name || 'Blender 3D overlay');
                        inner.replaceChildren(vid);
                    } else {
                        const ph = document.createElement('div');
                        ph.className = 'shot-tl-blender3d-placeholder';
                        ph.textContent = `${layer.name || '3D Scene'} (${layer.entity_kind || 'stage'} · unrendered)`;
                        inner.replaceChildren(ph);
                    }
                }
                const actions = document.createElement('div');
                actions.className = 'shot-tl-stage-actions';
                actions.innerHTML = stageActionsHtml(layer);
                const handles = ['nw', 'ne', 'sw', 'se'].map((dir) => {
                    const h = document.createElement('span');
                    h.className = `shot-tl-stage-resize is-${dir}`;
                    h.dataset.stageResize = dir;
                    h.title = 'Drag to resize overlay';
                    return h;
                });
                node.replaceChildren(inner, actions, ...handles);
            }
            node.classList.toggle('is-selected', layer.id === selectedLayerId);
            const boxAnchor = layer.width_pct == null && (layer.w != null || layer.h != null);
            const x = layer.x != null ? Number(layer.x) : (boxAnchor ? 4 : 50);
            const y = layer.y != null ? Number(layer.y) : (boxAnchor ? 6 : (layer.kind === 'text' ? 14 : 50));
            node.classList.toggle('is-near-top', (boxAnchor ? y : y - 10) < 12);
            const wPct = layer.width_pct != null ? Number(layer.width_pct) : (layer.w != null ? Number(layer.w) : (layer.kind === 'hyperframe' ? 92 : layer.kind === 'text' ? 84 : layer.kind === 'card' ? 24 : 38));
            const baseOp = layer.opacity != null ? Number(layer.opacity) : 1;
            const stageScale = Number(stageOverlays.style.getPropertyValue('--stage-scale')) || 1;
            const tr = computeLayerTransition(layer, localT, duration, stageScale);
            const rot = Number(layer.rotation) || 0;
            node.style.zIndex = layer.id === selectedLayerId ? '6' : String(layer.z ?? (layer.kind === 'image' ? 2 : layer.kind === 'text' ? 4 : 3));
            node.style.left = `${x}%`;
            node.style.top = `${y}%`;
            node.style.width = `${wPct}%`;
            if (boxAnchor && layer.h != null) node.style.height = `${Number(layer.h)}%`;
            else node.style.height = '';
            const fin = Math.max(0, Number(layer.fade_in) || 0);
            const fout = Math.max(0, Number(layer.fade_out) || 0);
            let fadeOp = 1;
            if (fin > 0 && localT < fin) fadeOp = localT / fin;
            if (fout > 0 && duration - localT < fout) fadeOp = Math.min(fadeOp, (duration - localT) / Math.max(0.05, fout));
            node.style.opacity = String(Math.max(0, Math.min(1, baseOp * tr.opacity * fadeOp)));
            const baseAnchor = boxAnchor ? 'translate(0, 0)' : 'translate(-50%, -50%)';
            node.style.transform = `${baseAnchor} translate(${tr.shiftX.toFixed(1)}px, ${tr.shiftY.toFixed(1)}px) scale(${tr.scale.toFixed(3)})${rot ? ` rotate(${rot}deg)` : ''}`;
            node.style.setProperty('--tl-progress', progress.toFixed(4));
            if (layer.kind === 'hyperframe') {
                const iframe = node.querySelector('iframe.shot-tl-hf-frame');
                if (iframe) {
                    const [w, h] = hyperframeDims(layer);
                    if (!node.style.height) node.style.aspectRatio = w + '/' + h;
                    const nw = node.clientWidth || 1;
                    const nh = node.clientHeight || Math.max(1, nw * (h / w));
                    Object.assign(iframe.style, {width: w + 'px', height: h + 'px',
                        transformOrigin: '0 0', transform: `scale(${nw / w},${nh / h})`});
                    const seekT = Math.max(0, (Number(layer.in_offset) || 0) + localT);
                    const lastSeek = Number(iframe.dataset.lastSeekT);
                    if (!Number.isFinite(lastSeek) || Math.abs(lastSeek - seekT) > 1e-4) {
                        iframe.dataset.lastSeekT = String(seekT);
                        seekHyperframeIframe(iframe, seekT);
                    }
                }
            } else if (layer.kind === 'video') {
                const vid = node.querySelector('video.shot-tl-stage-video');
                if (vid) {
                    const rawT = Math.max(0, Number(layer.source_start) || 0) + localT;
                    const hasDuration = Number.isFinite(vid.duration) && vid.duration > 0;
                    const atEnd = hasDuration && rawT >= vid.duration - 0.05;
                    const targetT = hasDuration ? Math.min(Math.max(0, vid.duration - 0.02), rawT) : rawT;
                    try {
                        if (!playing || atEnd) {
                            if (!vid.paused) vid.pause();
                            if (Math.abs((vid.currentTime || 0) - targetT) > 0.03) vid.currentTime = targetT;
                        } else if (vid.paused) {
                            vid.currentTime = targetT;
                            vid.play().catch(() => {});
                        } else if (Math.abs((vid.currentTime || 0) - targetT) > 0.14) {
                            vid.currentTime = targetT;
                        }
                    } catch { /* metadata not ready yet */ }
                }
            } else if (layer.kind === 'blender_3d') {
                const vid = node.querySelector('video.shot-tl-blender3d-video');
                if (vid) {
                    const w = Number(layer.canvas_width) || 1280;
                    const h = Number(layer.canvas_height) || 720;
                    if (!node.style.height) node.style.aspectRatio = `${w}/${h}`;
                    const rawT = Math.max(0, (Number(layer.in_offset) || 0) + localT);
                    const targetT = Number.isFinite(vid.duration) && vid.duration > 0 ? Math.min(Math.max(0, vid.duration - 0.02), rawT) : rawT;
                    try {
                        if (!playing) {
                            if (!vid.paused) vid.pause();
                            if (Math.abs((vid.currentTime || 0) - targetT) > 0.03) vid.currentTime = targetT;
                        } else if (vid.paused) {
                            vid.currentTime = targetT;
                            vid.play().catch(() => {});
                        } else if (Math.abs((vid.currentTime || 0) - targetT) > 0.14) {
                            vid.currentTime = targetT;
                        }
                    } catch { /* metadata not ready yet */ }
                }
            }
        }
    };

    const sampleCameraKeyframe = (keyframes, localT) => {
        if (!Array.isArray(keyframes) || !keyframes.length) return null;
        const clean = keyframes
            .map((k) => ({
                t: Math.max(0, Number(k?.t) || 0),
                zoom: Math.max(1, Math.min(3, Number(k?.zoom) || 1)),
                x: Math.max(0, Math.min(100, k?.x != null ? Number(k.x) : 50)),
                y: Math.max(0, Math.min(100, k?.y != null ? Number(k.y) : 50)),
            }))
            .sort((a, b) => a.t - b.t);
        if (clean.every((k) => Math.abs(k.zoom - 1) < 1e-3)) return null;
        if (localT <= clean[0].t) return clean[0];
        const last = clean[clean.length - 1];
        if (localT >= last.t) return last;
        for (let i = 0; i < clean.length - 1; i++) {
            const a = clean[i], b = clean[i + 1];
            if (localT >= a.t && localT <= b.t) {
                const p = Math.max(0, Math.min(1, (localT - a.t) / Math.max(1e-3, b.t - a.t)));
                const e = p * p * (3 - 2 * p);
                return {
                    zoom: a.zoom + (b.zoom - a.zoom) * e,
                    x: a.x + (b.x - a.x) * e,
                    y: a.y + (b.y - a.y) * e,
                };
            }
        }
        return last;
    };

    const applyStageCameraTransform = (mediaEl, clip) => {
        if (!mediaEl) return;
        const cam = clip ? sampleCameraKeyframe(clip.camera_keyframes, Math.max(0, time - clip.start)) : null;
        if (!cam || cam.zoom <= 1.001) {
            mediaEl.style.transform = '';
            mediaEl.style.transformOrigin = '';
            return;
        }
        // Clamp pan so zoomed frame stays filled edge-to-edge without black gaps
        const halfView = 50 / cam.zoom;
        const cx = Math.max(halfView, Math.min(100 - halfView, cam.x));
        const cy = Math.max(halfView, Math.min(100 - halfView, cam.y));
        const tx = (50 - cx) * cam.zoom;
        const ty = (50 - cy) * cam.zoom;
        mediaEl.style.transformOrigin = '50% 50%';
        mediaEl.style.transform = `translate(${tx.toFixed(2)}%, ${ty.toFixed(2)}%) scale(${cam.zoom.toFixed(4)})`;
    };

    const syncClipVideo = (clip) => {
        if (!clipVideo) return false;
        const url = clip?.media_path ? mediaSrcFor(clip.media_path) : '';
        if (!url) {
            clipVideoFailed = false;
            if (activeClipVideoUrl) {
                try { clipVideo.pause(); clipVideo.removeAttribute('src'); clipVideo.load?.(); } catch {}
                activeClipVideoUrl = '';
            }
            clipVideo.hidden = true;
            return false;
        }
        if (activeClipVideoUrl !== url) {
            activeClipVideoUrl = url;
            clipVideoFailed = false;
            clipVideo.src = url;
        }
        if (clipVideoFailed) {
            clipVideo.hidden = true;
            return false;
        }
        clipVideo.hidden = false;
        applyStageCameraTransform(clipVideo, clip);
        clipVideo.muted = Boolean(muted || clip.muted);
        try {
            clipVideo.volume = Math.max(0, Math.min(1, Number(clip.volume ?? 1)));
            if (clipVideo.playbackRate !== playbackRate) clipVideo.playbackRate = playbackRate;
        } catch {}
        const targetTime = Math.max(0, (Number(clip.source_start) || 0) + (time - clip.start));
        try {
            const clamped = clipVideo.duration ? Math.min(Math.max(0, clipVideo.duration - 0.04), targetTime) : targetTime;
            const drift = Math.abs((clipVideo.currentTime || 0) - clamped);
            if (!playing) {
                if (!clipVideo.paused) clipVideo.pause();
                if (drift > 0.001) clipVideo.currentTime = clamped;
            } else {
                if (drift > 0.08) clipVideo.currentTime = clamped;
                if (clipVideo.paused) clipVideo.play().catch(() => {});
            }
        } catch { /* metadata not ready */ }
        const local = time - clip.start;
        const span = Math.max(0.05, clip.duration);
        const fin = Math.max(0, Number(clip.fade_in) || 0);
        const fout = Math.max(0, Number(clip.fade_out) || 0);
        let shotOp = 1;
        if (fin > 0 && local < fin) shotOp = local / fin;
        if (fout > 0 && span - local < fout) shotOp = Math.min(shotOp, (span - local) / fout);
        clipVideo.style.opacity = String(Math.max(0, Math.min(1, shotOp)));
        // Prebuffer next clip's video URL 2 seconds before a chapter/shot cut to avoid decode stalls.
        const curIdx = clips.indexOf(clip);
        if (curIdx >= 0 && curIdx + 1 < clips.length && (clip.end - time) < 2.0) {
            const nextClip = clips[curIdx + 1];
            const nextUrl = nextClip?.media_path ? mediaSrcFor(nextClip.media_path) : '';
            if (nextUrl && nextUrl !== activeClipVideoUrl) {
                if (!el._standbyVideo) {
                    const sv = document.createElement('video');
                    sv.preload = 'auto';
                    sv.muted = true;
                    sv.playsInline = true;
                    el._standbyVideo = sv;
                }
                if (el._standbyVideo.dataset.url !== nextUrl) {
                    el._standbyVideo.dataset.url = nextUrl;
                    el._standbyVideo.src = nextUrl;
                    try { el._standbyVideo.currentTime = Math.max(0, Number(nextClip.source_start) || 0); } catch {}
                }
            }
        }
        return true;
    };

    let shownIndex = -2;
    const paint = () => {
        playhead.style.left = pct(time);
        playhead.setAttribute('aria-valuenow', String(Math.round(time * FPS)));
        playhead.setAttribute('aria-valuetext', clockAt(time));
        $('[data-tl-time]').textContent = `${clockAt(time)} / ${clockAt(total)}`;
        const fadeClip = clips[clipIndexAt(clips, time)];
        for (const which of ['in', 'out']) {
            const input = $(`[data-tl-shot-fade="${which}"]`);
            if (!input || document.activeElement === input) continue;
            const val = String(Number(fadeClip?.[`fade_${which}`]) || 0);
            if (input.value !== val) input.value = val;
        }
        const i = clipIndexAt(clips, time);
        const inside = i >= 0 && time >= clips[i].start - 1e-6 && time < clips[i].end - 1e-6;
        const idx = inside || (i === clips.length - 1 && time >= total - 1e-6) ? i : -1;
        const clip = clips[idx];
        const stills = images[idx] || [];
        const progress = clip ? (time - clip.start) / clip.duration : 0;
        const frame = shotFrameAt(stills, progress, clip?.end_hold, clip?.duration);
        const first = frame.first?.src || '';
        const next = frame.next?.src || '';
        const showSplit = previewMode === 'split' && Boolean(previzVideo?.getAttribute('src')) && Boolean(finalVideo?.getAttribute('src'));
        const showPreviz = previewMode === 'previz' && Boolean(previzVideo?.getAttribute('src'));
        const showFinal = previewMode === 'final' && Boolean(finalVideo?.getAttribute('src'));
        if (showSplit) {
            frameImg.hidden = true;
            nextImage.hidden = true;
            noImage.hidden = true;
            if (clipVideo) { try { clipVideo.pause(); } catch {} clipVideo.hidden = true; }
            if (stageOverlays) stageOverlays.hidden = true;
            if (vttCaptionEl) vttCaptionEl.hidden = true;
            previzVideo.hidden = false;
            finalVideo.hidden = false;
            if (splitOverlay) splitOverlay.hidden = false;
            applySplitVisual();
            for (const v of [previzVideo, finalVideo]) {
                try {
                    const targetTime = Math.min(v.duration || time, time);
                    const drift = Math.abs((v.currentTime || 0) - targetTime);
                    if (playing ? drift > 0.14 : drift > 0.04) v.currentTime = targetTime;
                } catch {}
            }
        } else {
            if (splitOverlay) splitOverlay.hidden = true;
            const activePreviewVideo = showFinal ? finalVideo : showPreviz ? previzVideo : null;
            if (activePreviewVideo) {
                frameImg.hidden = true;
                nextImage.hidden = true;
                noImage.hidden = true;
                if (clipVideo) { try { clipVideo.pause(); } catch {} clipVideo.hidden = true; }
                if (stageOverlays) stageOverlays.hidden = true;
                if (vttCaptionEl) vttCaptionEl.hidden = true;
                if (previzVideo && previzVideo !== activePreviewVideo) previzVideo.hidden = true;
                if (finalVideo && finalVideo !== activePreviewVideo) finalVideo.hidden = true;
                activePreviewVideo.hidden = false;
                try {
                    const targetTime = Math.min(activePreviewVideo.duration || time, time);
                    const drift = Math.abs((activePreviewVideo.currentTime || 0) - targetTime);
                    if (playing ? drift > 0.14 : drift > 0.04) activePreviewVideo.currentTime = targetTime;
                } catch { /* metadata not ready yet */ }
            } else {
                if (previzVideo) previzVideo.hidden = true;
                if (finalVideo) finalVideo.hidden = true;
            if (stageOverlays) stageOverlays.hidden = false;
            const usingClipVideo = syncClipVideo(clip);
            if (usingClipVideo) {
                frameImg.hidden = true;
                nextImage.hidden = true;
                noImage.hidden = true;
            } else {
                if (first && frameImg.getAttribute('src') !== first) frameImg.src = first;
                if (next && nextImage.getAttribute('src') !== next) nextImage.src = next;
                frameImg.hidden = clipVideoFailed || !first;
                nextImage.hidden = clipVideoFailed || !next || frame.opacity === 0;
                nextImage.style.opacity = frame.opacity;
                const hasVisualAtTime = layers.some((layer) => {
                    if (layer.hidden || !isVisualLayer(layer)) return false;
                    const { start, end } = layerSpan(layer, 2);
                    return time >= start - 1e-6 && time < end - 1e-6;
                });
                noImage.textContent = clipVideoFailed && clip?.media_path ? 'Video could not load. Check the source file.' : 'No image for this shot yet';
                noImage.hidden = idx < 0 || (Boolean(first) && !clipVideoFailed) || (!clipVideoFailed && hasVisualAtTime);
                if (!frameImg.hidden && frameImg.complete && frameImg.naturalWidth) fitStage();
            }
            stageOverlays.hidden = clipVideoFailed;
            syncStageOverlays();
            syncCaptions();
            if (clipVideoFailed) vttCaptionEl.hidden = true;
            }
        }
        if (scenesLayer && !scenesLayer.hidden) {
            const spans = computeSceneSpans(scenesList, clips);
            const active = spans.find((s) => time >= s.start - 1e-6 && time < s.end - 1e-6);
            scenesLayer.querySelectorAll('[data-tl-scene-id]').forEach((btn) => {
                btn.classList.toggle('is-active', Boolean(active && btn.dataset.tlSceneId === active.id));
            });
        }
        el.querySelectorAll('.shot-tl-hf-step').forEach((btn) => {
            const lid = btn.dataset.tlHfStepLayer;
            const sIdx = Number(btn.dataset.tlHfStepIdx);
            const stepStart = Number(btn.dataset.tlHfStepStart);
            const stepEnd = Number(btn.dataset.tlHfStepEnd);
            const isCurrent = Number.isFinite(stepStart) && Number.isFinite(stepEnd)
                && time >= stepStart - 1e-6 && time < stepEnd - 1e-6;
            const isActive = String(selectedLayerId ?? '') === lid && selectedStepIndex === sIdx;
            btn.classList.toggle('is-current-step', isCurrent);
            btn.classList.toggle('is-active-step', isActive);
        });
        if (idx !== shownIndex) {
            shownIndex = idx;
            onShownClip?.(clips, idx, opener => openShot(idx, opener));
            $('[data-tl-prev]').disabled = idx < 0 ? !clips.some(c => c.start < time) : idx === 0;
            $('[data-tl-next]').disabled = idx < 0 ? !clips.some(c => c.start > time) : idx === clips.length - 1;
            if (idx >= 0 && idx !== selectedIndex && !dragEdit) selectClip(idx, { auto: true });
            el.querySelectorAll('.shot-tl-clip.is-current, .shot-tl-cap.is-current').forEach((n) => n.classList.remove('is-current'));
            if (idx >= 0) el.querySelectorAll(`[data-tl-clip="${idx}"], [data-tl-cap="${idx}"]`).forEach((n) => n.classList.add('is-current'));
            frameImg.alt = idx >= 0 ? (clips[idx].caption || `Shot ${idx + 1}`) : '';

        }
    };

    const syncAudioTime = () => {
        if (!audioEl) return;
        try {
            if (Math.abs((audioEl.currentTime || 0) - time) > 0.001) audioEl.currentTime = Math.min(audioEl.duration || time, time);
        } catch { /* metadata not ready yet */ }
    };

    const seek = (t, clip = null) => {
        const snapped = clip && t === clip.start ? t : snapFrame(t);
        const position = clip && (snapped < clip.start || snapped >= clip.end) ? clip.start : snapped;
        time = Math.max(0, Math.min(Math.max(playbackEnd(), targetSec || 0), position));
        if (playing) { playFrom = time; playAt = performance.now(); }
        syncAudioTime();
        syncGenAudio();
        paint();
    };

    const stop = () => {
        playing = false;
        previewEl?.classList.toggle('is-playback-locked', false);
        sceneStopAt = null;
        cancelAnimationFrame(raf);
        raf = 0;
        if (audioEl) { try { audioEl.pause(); } catch {} }
        if (previzVideo) { try { previzVideo.pause(); } catch {} }
        if (finalVideo) { try { finalVideo.pause(); } catch {} }
        if (clipVideo) { try { clipVideo.pause(); } catch {} }
        stageOverlays?.querySelectorAll('video.shot-tl-blender3d-video').forEach((v) => { try { v.pause(); } catch {} });
        syncGenAudio();
        const b = $('[data-tl-play]');
        b.classList.remove('is-playing');
        b.setAttribute('aria-label', 'Play');
        b.title = 'Play (Space)';
    };

    const playbackEnd = () => {
        const finalDur = previewMode === 'final' && Number.isFinite(finalVideo?.duration) && finalVideo.duration > 0 ? finalVideo.duration : 0;
        return Math.max(total, audioDur || 0, layerEnd(), finalDur);
    };
    const tick = (now) => {
        const playEnd = playbackEnd();
        const ceiling = sceneStopAt != null ? Math.min(playEnd, sceneStopAt) : playEnd;
        time = Math.min(ceiling, playFrom + ((now - playAt) / 1000) * playbackRate);
        syncGenAudio();
        paint();
        keepPlayheadVisible();
        if (time >= ceiling) { stop(); return; }
        raf = requestAnimationFrame(tick);
    };

    const applyPlaybackRate = (nextRate) => {
        const rate = Math.max(0.25, Math.min(4, Number(nextRate) || 1));
        playbackRate = rate;
        if (speedSel && Number(speedSel.value) !== rate) speedSel.value = String(rate);
        if (playing) {
            playFrom = time;
            playAt = performance.now();
        }
        try { if (audioEl) audioEl.playbackRate = rate; } catch {}
        try { if (clipVideo) clipVideo.playbackRate = rate; } catch {}
        try { if (previzVideo) previzVideo.playbackRate = rate; } catch {}
        try { if (finalVideo) finalVideo.playbackRate = rate; } catch {}
        for (const a of genAudio.values()) { try { a.playbackRate = rate; } catch {} }
        stageOverlays?.querySelectorAll('video.shot-tl-blender3d-video').forEach((v) => { try { v.playbackRate = rate; } catch {} });
    };

    const scrollLayerIntoView = (layerId) => {
        if (!scroll || !track || layerId == null) return;
        const bar = track.querySelector(`[data-tl-layer-move="${CSS.escape(String(layerId))}"]`);
        if (!bar) return;
        const sRect = scroll.getBoundingClientRect();
        const bRect = bar.getBoundingClientRect();
        const labelW = trackLabels?.offsetWidth || 96;
        let nextTop = scroll.scrollTop;
        let nextLeft = scroll.scrollLeft;
        const relTop = bRect.top - sRect.top;
        const relBot = bRect.bottom - sRect.top;
        if (relTop < 28 || relBot > sRect.height - 28) {
            nextTop = Math.max(0, scroll.scrollTop + relTop - (sRect.height - bRect.height) / 2);
        }
        const relLeft = bRect.left - sRect.left;
        const relRight = bRect.right - sRect.left;
        if (relLeft < labelW + 12 || relRight > sRect.width - 16) {
            nextLeft = Math.max(0, scroll.scrollLeft + relLeft - labelW - Math.max(24, (sRect.width - labelW - bRect.width) / 3));
        }
        if (Math.abs(nextTop - scroll.scrollTop) > 1 || Math.abs(nextLeft - scroll.scrollLeft) > 1) {
            scroll.scrollTo({ top: nextTop, left: nextLeft, behavior: 'smooth' });
        }
        bar.classList.remove('is-just-focused');
        void bar.offsetWidth;
        bar.classList.add('is-just-focused');
    };

    const syncFullscreenUi = () => {
        const isFs = Boolean(previewEl && document.fullscreenElement === previewEl);
        previewEl?.classList.toggle('is-fullscreen', isFs);
        previewEl?.classList.toggle('is-playback-locked', stageLocked());
        if (fullscreenBtn) {
            fullscreenBtn.classList.toggle('is-fullscreen', isFs);
            fullscreenBtn.setAttribute('aria-pressed', String(isFs));
            fullscreenBtn.setAttribute('aria-label', isFs ? 'Exit fullscreen' : 'Fullscreen preview');
            fullscreenBtn.title = isFs ? 'Exit fullscreen (Esc / F)' : 'Fullscreen preview (F)';
        }
        requestAnimationFrame(() => fitStage());
    };

    const toggleFullscreen = async () => {
        if (!previewEl) return;
        try {
            if (document.fullscreenElement === previewEl) {
                await document.exitFullscreen();
            } else if (previewEl.requestFullscreen) {
                await previewEl.requestFullscreen();
            }
        } catch { /* fullscreen blocked or unsupported */ }
        syncFullscreenUi();
    };

    const play = () => {
        if (!clips.length) return;
        if (sceneStopAt == null && atPlaybackEnd(time, playbackEnd(), FPS)) {
            time = 0;
            keepPlayheadVisible();
        }
        playing = true;
        previewEl?.classList.toggle('is-playback-locked', stageLocked());
        playFrom = time;
        playAt = performance.now();
        if (audioEl) {
            try { audioEl.playbackRate = playbackRate; } catch {}
            syncAudioTime();
            audioEl.play().catch(() => {});
        }
        if ((previewMode === 'previz' || previewMode === 'split') && previzVideo?.getAttribute('src')) {
            syncPrevizMute();
            try {
                previzVideo.playbackRate = playbackRate;
                previzVideo.currentTime = Math.min(previzVideo.duration || time, time);
            } catch {}
            previzVideo.play().catch(() => {});
        }
        if ((previewMode === 'final' || previewMode === 'split') && finalVideo?.getAttribute('src')) {
            syncPrevizMute();
            try {
                finalVideo.playbackRate = playbackRate;
                finalVideo.currentTime = Math.min(finalVideo.duration || time, time);
            } catch {}
            finalVideo.play().catch(() => {});
        }
        syncGenAudio();
        paint();
        const b = $('[data-tl-play]');
        b.classList.add('is-playing');
        b.setAttribute('aria-label', 'Pause');
        b.title = 'Pause (Space)';
        raf = requestAnimationFrame(tick);
    };

    const step = (frames) => { if (playing) stop(); seek(time + frames / FPS); keepPlayheadVisible(); };
    const timeAt = (clientX) => {
        const r = track.getBoundingClientRect();
        return Math.max(0, ((clientX - r.left) / Math.max(1, r.width)) * projectDuration);
    };

    const persistChangedClips = (changedIndices) => {
        if (!onUpdateClips || !changedIndices.length) return;
        const edits = changedIndices.map((idx) => {
            const c = clips[idx];
            return {
                board: c.board,
                node: c.node,
                start_s: round2(Math.max(0, c.start - (c.boardOffset || 0))),
                end_s: round2(Math.max(MIN_CLIP_SECONDS, c.end - (c.boardOffset || 0))),
                ...(c.media_path && c.source_start != null ? { source_start: round2(Math.max(0, Number(c.source_start) || 0)) } : {}),
            };
        });
        onUpdateClips(edits);
    };

    const applyClipBounds = (idx, nextStart, nextEnd, { ripple = rippleEnabled, commit = true } = {}) => {
        const c = clips[idx];
        if (!c) return;
        const oldEnd = c.end;
        const safeStart = round2(Math.max(c.boardOffset || 0, nextStart));
        const safeEnd = round2(Math.max(safeStart + MIN_CLIP_SECONDS, nextEnd));
        const delta = round2(safeEnd - oldEnd);
        c.start = safeStart;
        c.end = safeEnd;
        c.duration = round2(safeEnd - safeStart);
        const changed = [idx];
        if (ripple && Math.abs(delta) >= 0.005) {
            for (let j = idx + 1; j < clips.length; j += 1) {
                if (clips[j].board === c.board) {
                    clips[j].start = round2(Math.max(c.boardOffset || 0, clips[j].start + delta));
                    clips[j].end = round2(clips[j].start + clips[j].duration);
                    changed.push(j);
                } else {
                    clips[j].boardOffset = round2(Math.max(0, (clips[j].boardOffset || 0) + delta));
                    clips[j].start = round2(Math.max(0, clips[j].start + delta));
                    clips[j].end = round2(clips[j].start + clips[j].duration);
                }
            }
        }
        refreshScaleAndRender();
        if (commit) persistChangedClips(changed);
    };

    const selectClip = (idx, { auto = false } = {}) => {
        if (idx < 0 || idx >= clips.length) return;
        selectedIndex = idx;
        el.querySelectorAll('.shot-tl-clip.is-selected, .shot-tl-cap.is-selected').forEach((n) => n.classList.remove('is-selected'));
        el.querySelectorAll(`[data-tl-clip="${idx}"], [data-tl-cap="${idx}"]`).forEach((n) => n.classList.add('is-selected'));
        onSelectClip?.(clips[idx], idx, { auto });
    };

    const selectAudioClip = (id) => {
        const layer = layers.find((l) => isAudioLayer(l) && l.id === id);
        if (!layer) return;
        selectedAudioId = id;
        el.querySelectorAll('.shot-tl-gen-audio-clip').forEach((n) => n.classList.toggle('is-selected', n.dataset.tlGenAudioId === id));
        const { start, end } = audioSpan(layer);
        onSelectAudioClip?.(layer, { start_s: round2(start), end_s: round2(end) });
    };

    const addMarkerAtTime = (targetTime = time) => {
        const t = round2(Math.max(0, targetTime));
        const existing = markers.find((m) => Math.abs(m.time - t) < 0.05);
        if (existing) return;
        pushUndo();
        markers = normalizeTimelineMarkers([...markers, { id: `m-${Date.now()}`, type: 'marker', time: t, title: `Beat ${markers.length + 1}`, color: 'amber' }]);
        renderTracks();
        onMarkersChange?.(markers);
    };

    const splitClipAt = (c, atTime) => {
        if (!onSplitClip || !c) return;
        const splitLocal = round2(atTime - (c.boardOffset || 0));
        const localStart = round2(c.start - (c.boardOffset || 0));
        const localEnd = round2(c.end - (c.boardOffset || 0));
        if (splitLocal <= localStart + MIN_CLIP_SECONDS || splitLocal >= localEnd - MIN_CLIP_SECONDS) return;
        onSplitClip(c, splitLocal);
    };

    const splitAtPlayhead = () => {
        const idx = clipIndexAt(clips, time);
        splitClipAt(clips[idx], time);
    };

    const reorderSelected = (dir) => {
        if (!onReorderClips || selectedIndex < 0) return;
        const target = selectedIndex + dir;
        if (target < 0 || target >= clips.length) return;
        const a = clips[selectedIndex], b = clips[target];
        if (a.board !== b.board) return;
        const boardClips = clips.filter((c) => c.board === a.board);
        const keys = boardClips.map((c) => c.node?.screenKey || c.node?.key);
        const ai = keys.indexOf(a.node?.screenKey || a.node?.key);
        const bi = keys.indexOf(b.node?.screenKey || b.node?.key);
        if (ai < 0 || bi < 0) return;
        [keys[ai], keys[bi]] = [keys[bi], keys[ai]];
        onReorderClips(a.board, keys);
    };

    const jumpShot = (direction) => {
        const index = shownIndex >= 0 ? shownIndex + direction
            : direction > 0 ? clips.findIndex(c => c.start > time) : clips.findLastIndex(c => c.start < time);
        if (!clips[index]) return;
        stop();
        selectClip(index);
        seek(clips[index].start, clips[index]);
        keepPlayheadVisible();
    };
    const togglePlayback = () => playing ? stop() : play();
    $('[data-tl-play]').onclick = togglePlayback;
    $('[data-tl-prev]').onclick = () => jumpShot(-1);
    $('[data-tl-next]').onclick = () => jumpShot(1);
    speedSel?.addEventListener('change', (e) => {
        e.stopPropagation();
        applyPlaybackRate(speedSel.value);
    });
    el.querySelector('.shot-tl-transport')?.addEventListener('change', (ev) => {
        const which = ev.target.dataset.tlShotFade;
        if (!which) return;
        const clip = clips[clipIndexAt(clips, time)];
        if (!clip) return;
        const seconds = Math.max(0, Math.min(2, Number(ev.target.value) || 0));
        clip[`fade_${which}`] = seconds;
        clip.join = (Number(clip.fade_in) || Number(clip.fade_out)) ? 'fade' : 'cut';
        onShotJoin?.(clip);
    });
    fullscreenBtn?.addEventListener('click', (e) => {
        e.stopPropagation();
        toggleFullscreen();
    });
    // Return pointer focus to the editor without stealing Tab focus from keyboard users.
    el.addEventListener('click', (e) => {
        if (e.target.closest('select, input, textarea')) return;
        if (e.detail && e.target.closest('.shot-tl-transport, [data-tl-cap], [data-tl-marker-id], .shot-tl-preview')) {
            el.focus({ preventScroll: true });
        }
    });
    $('[data-tl-zoom-in]').onclick = () => applyZoom(zoom * ZOOM_STEP);
    $('[data-tl-zoom-out]').onclick = () => applyZoom(zoom / ZOOM_STEP);
    $('[data-tl-add-layer]')?.addEventListener('click', (e) => {
        e.stopPropagation();
        const btn = e.currentTarget;
        openLayerMenu(btn, {
            returnFocus: btn,
            onPick: (kind) => openEditorForLayer({ kind, start: round2(time) }, btn),
            extraActions: extraLayerMenuActions(),
        });
    });
    trackLabels?.addEventListener('click', (e) => {
        const muteBtn = e.target.closest('[data-lbl-mute]');
        if (muteBtn) {
            e.stopPropagation();
            const ly = layers.find((l) => String(l.id) === String(muteBtn.dataset.lblMute));
            if (ly) {
                pushUndo();
                const next = !ly.muted;
                layers.filter(x => sameTrack(x, ly)).forEach(x => { x.muted = next; });
                syncGenAudio();
                commitLayers();
            }
            return;
        }
        const soloBtn = e.target.closest('[data-lbl-solo]');
        if (soloBtn) {
            e.stopPropagation();
            const lid = soloBtn.dataset.lblSolo;
            soloAudioId = soloAudioId === lid ? null : lid;
            syncGenAudio();
            renderTracks();
        }
    });
    const audioFileInput = $('[data-tl-audio-file]');
    $('[data-tl-audio]')?.addEventListener('click', (e) => {
        if (e.target.closest('[data-tl-attach-audio]')) {
            e.stopPropagation();
            audioFileInput?.click();
        }
    });
    audioFileInput?.addEventListener('change', async () => {
        const file = audioFileInput.files?.[0];
        audioFileInput.value = '';
        if (!file) return;
        if (onUploadAudio) {
            const uploaded = await onUploadAudio(file);
            if (uploaded?.url) {
                attachAudioElement(uploaded);
                refreshScaleAndRender();
                return;
            }
        }
        const blobUrl = URL.createObjectURL(file);
        attachAudioElement({ url: blobUrl, name: file.name });
        refreshScaleAndRender();
    });
    $('[data-tl-mute]')?.addEventListener('click', (e) => {
        muted = !muted;
        if (audioEl) audioEl.muted = muted;
        genAudio.forEach((entry) => { entry.el.muted = muted; });
        if (clipVideo) clipVideo.muted = muted;
        syncPrevizMute();
        syncGenAudio();
        paint();
        const btn = e.currentTarget;
        btn.classList.toggle('is-muted', muted);
        btn.setAttribute('aria-pressed', String(muted));
        btn.setAttribute('aria-label', muted ? 'Unmute audio' : 'Mute audio');
        btn.title = muted ? 'Unmute audio' : 'Mute audio';
    });
    // Markers click to seek
    markersLayer.addEventListener('click', (e) => {
        const btn = e.target.closest('[data-tl-marker-id]');
        if (!btn) return;
        e.stopPropagation();
        const m = markers.find((x) => x.id === btn.dataset.tlMarkerId);
        if (m) { if (playing) stop(); seek(m.time); }
    });
    scenesLayer?.addEventListener('click', (e) => {
        const btn = e.target.closest('[data-tl-scene-id]');
        if (!btn) return;
        e.stopPropagation();
        const span = computeSceneSpans(scenesList, clips).find((s) => s.id === btn.dataset.tlSceneId);
        if (!span) return;
        if (playing) stop();
        selectClip(span.firstClipIndex);
        seek(span.start, clips[span.firstClipIndex]);
        keepPlayheadVisible();
        onSelectScene?.(span);
    });

    captionsRow.addEventListener('click', (e) => {
        const button = e.target.closest('[data-tl-cap]');
        if (!button) return;
        const idx = Number(button.dataset.tlCap);
        const clip = clips[idx];
        if (!clip) return;
        if (playing) stop();
        selectClip(idx);
        seek(clip.start, clip);
        keepPlayheadVisible();
    });
    const openShot = (index, opener) => {
        if (!clips[index] || !onOpenShot) return;
        if (playing) stop();
        selectClip(index);
        seek(clips[index].start, clips[index]);
        onOpenShot(clips[index], index, opener);
    };
    const ac = new AbortController();
    const contextMenu = document.createElement('div');
    contextMenu.className = 'board-context-menu shot-tl-context-menu hidden';
    contextMenu.setAttribute('role', 'menu');
    contextMenu.setAttribute('aria-label', 'Timeline actions');
    document.body.append(contextMenu);

    let menuReturnFocus = null;
    const closeContextMenu = ({ restoreFocus = false } = {}) => {
        if (contextMenu.classList.contains('hidden')) return;
        contextMenu.classList.add('hidden');
        contextMenu.replaceChildren();
        const target = restoreFocus ? menuReturnFocus : null;
        menuReturnFocus = null;
        target?.focus?.({ preventScroll: true });
    };
    const openContextMenu = (clientX, clientY, items, returnFocus = null) => {
        closeContextMenu();
        if (!items.length) return;
        menuReturnFocus = returnFocus;
        contextMenu.replaceChildren(...items.map((item) => {
            if (item.separator) {
                const sep = document.createElement('div');
                sep.className = 'plan-actions-divider';
                sep.setAttribute('role', 'separator');
                return sep;
            }
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.setAttribute('role', item.checked !== undefined ? 'menuitemcheckbox' : 'menuitem');
            if (item.checked !== undefined) btn.setAttribute('aria-checked', String(Boolean(item.checked)));
            if (item.disabled) btn.disabled = true;
            if (item.title) btn.title = item.title;
            btn.textContent = item.label;
            btn.addEventListener('click', () => {
                closeContextMenu();
                item.action?.();
            });
            return btn;
        }));
        contextMenu.classList.remove('hidden');
        contextMenu.style.position = 'fixed';
        contextMenu.style.left = '0px';
        contextMenu.style.top = '0px';
        const rect = contextMenu.getBoundingClientRect();
        const left = Math.max(8, Math.min(clientX, window.innerWidth - rect.width - 8));
        const top = Math.max(8, Math.min(clientY, window.innerHeight - rect.height - 8));
        contextMenu.style.left = `${Math.round(left)}px`;
        contextMenu.style.top = `${Math.round(top)}px`;
        contextMenu.querySelector('button:not(:disabled)')?.focus({ preventScroll: true });
    };
    contextMenu.addEventListener('keydown', (e) => {
        const items = [...contextMenu.querySelectorAll('button:not(:disabled)')];
        if (!items.length) return;
        const idx = items.indexOf(document.activeElement);
        if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeContextMenu({ restoreFocus: true }); }
        else if (e.key === 'ArrowDown') { e.preventDefault(); items[(idx + 1) % items.length].focus(); }
        else if (e.key === 'ArrowUp') { e.preventDefault(); items[(idx - 1 + items.length) % items.length].focus(); }
        else if (e.key === 'Home') { e.preventDefault(); items[0].focus(); }
        else if (e.key === 'End') { e.preventDefault(); items[items.length - 1].focus(); }
        else if (e.key === 'Tab') { closeContextMenu(); }
    });
    document.addEventListener('pointerdown', (e) => {
        if (!contextMenu.contains(e.target)) closeContextMenu();
    }, { signal: ac.signal });
    window.addEventListener('blur', () => closeContextMenu(), { signal: ac.signal });
    scroll.addEventListener('scroll', () => closeContextMenu(), { passive: true, signal: ac.signal });

    track.addEventListener('click', (e) => {
        const stepBtn = e.target.closest('[data-tl-hf-step-idx]');
        if (!stepBtn) return;
        e.stopPropagation();
        const lid = stepBtn.dataset.tlHfStepLayer;
        const sIdx = Number(stepBtn.dataset.tlHfStepIdx);
        const startAt = Number(stepBtn.dataset.tlHfStepStart);
        const layer = layers.find((l) => String(l.id) === String(lid));
        if (!layer || !Number.isFinite(startAt)) return;
        if (playing) stop();
        selectedLayerId = layer.id;
        selectedStepIndex = sIdx;
        seek(startAt);
        keepPlayheadVisible();
        onSelectLayer?.(layer, { stepIndex: sIdx, step: layer.steps?.[sIdx] || null, time: startAt });
        el.querySelectorAll('.shot-tl-overlay-clip').forEach((n) => n.classList.toggle('is-selected', n.dataset.tlLayerMove === String(layer.id)));
        paint();
    });

    track.addEventListener('dblclick', (e) => {
        if (e.target.closest('[data-tl-trim], [data-tl-layer-trim]')) return;
        const stepBtn = e.target.closest('[data-tl-hf-step-idx]');
        if (stepBtn) {
            const lid = stepBtn.dataset.tlHfStepLayer;
            const startAt = Number(stepBtn.dataset.tlHfStepStart);
            const targetLayer = layers.find((l) => String(l.id) === String(lid));
            if (targetLayer) {
                if (playing) stop();
                selectedLayerId = targetLayer.id;
                selectedStepIndex = Number(stepBtn.dataset.tlHfStepIdx);
                if (onPreviewEdit && targetLayer.steps?.length) {
                    review(targetLayer, Number.isFinite(startAt) ? startAt : time).catch((err) => window.alert(err.message));
                } else {
                    openEditorForLayer(targetLayer, stepBtn);
                }
                return;
            }
        }
        const layerEl = e.target.closest('[data-tl-layer-move], [data-tl-layer-id]');
        if (layerEl) {
            const lid = layerEl.dataset.tlLayerMove || layerEl.dataset.tlLayerId;
            const targetLayer = layers.find((l) => String(l.id) === String(lid));
            if (targetLayer) {
                if (playing) stop();
                openEditorForLayer(targetLayer, layerEl);
                return;
            }
        }
        const block = e.target.closest('[data-tl-clip], [data-tl-cap]');
        if (!block) return;
        const index = Number(block.dataset.tlClip ?? block.dataset.tlCap);
        openShot(index, captionsRow.querySelector(`[data-tl-cap="${index}"]`));
    });
    track.addEventListener('contextmenu', (e) => {
        e.preventDefault();
        e.stopPropagation();
        const clickTime = snapFrame(Math.min(Math.max(total, targetSec || 0, layerEnd()), timeAt(e.clientX)));
        const addLayerMenuItem = {
            label: 'Add layer here...',
            action: () => openLayerMenu({ clientX: e.clientX, clientY: e.clientY }, {
                returnFocus: el,
                onPick: (kind) => openEditorForLayer({ kind, start: round2(clickTime) }, el),
                extraActions: extraLayerMenuActions(),
            }),
        };
        const undoRedoItems = [
            { label: 'Undo (Cmd+Z)', disabled: undoStack.length === 0, action: () => undo() },
            { label: 'Redo (Cmd+Shift+Z)', disabled: redoStack.length === 0, action: () => redo() },
        ];
        const directorMenuItems = extraLayerMenuActions();
        const exportMenuItems = onExportMp4 ? [{ separator: true }, ...undoRedoItems, ...(directorMenuItems.length ? [{ separator: true }, ...directorMenuItems] : []), { separator: true }, { label: 'Export MP4...', action: triggerExportMp4 }] : [{ separator: true }, ...undoRedoItems, ...(directorMenuItems.length ? [{ separator: true }, ...directorMenuItems] : [])];

        const markerBtn = e.target.closest('[data-tl-marker-id]');
        if (markerBtn) {
            const marker = markers.find((x) => x.id === markerBtn.dataset.tlMarkerId);
            if (!marker) return;
            openContextMenu(e.clientX, e.clientY, [
                { label: 'Jump to marker', action: () => { if (playing) stop(); seek(marker.time); } },
                { label: 'Delete marker', action: () => { pushUndo(); markers = markers.filter((x) => x.id !== marker.id); renderTracks(); onMarkersChange?.(markers); } },
            ], markerBtn);
            return;
        }
        const layerEl = e.target.closest('[data-tl-layer-id], [data-tl-layer-move]');
        if (layerEl) {
            const lid = layerEl.dataset.tlLayerMove || layerEl.dataset.tlLayerId;
            const targetLayer = layers.find((l) => String(l.id) === String(lid));
            if (targetLayer) {
                const items = [
                    ...(onPreviewEdit && (targetLayer.lines?.length || ['captions','hyperframe','text'].includes(targetLayer.kind))
                        ? [{label: targetLayer.lines ? 'Regenerate one line...' : isCaptionLayer(targetLayer) ? 'Edit caption...' : 'Preview AI edit...',
                            action: () => review(targetLayer, clickTime).catch(e => window.alert(e.message))}] : []),
                    { label: 'Edit layer...', action: () => openEditorForLayer(targetLayer, layerEl) },
                    {
                        label: 'Duplicate layer',
                        action: () => {
                            pushUndo();
                            const copy = {
                                ...targetLayer,
                                id: `${targetLayer.kind || 'layer'}-${Date.now().toString(36)}`,
                                name: `${targetLayer.name || 'Layer'} (copy)`,
                                start: round2((Number(targetLayer.start) || 0) + 0.5),
                            };
                            layers.push(copy);
                            selectedLayerId = copy.id;
                            commitLayers();
                        },
                    },
                ];
                if (isAudioLayer(targetLayer)) {
                    items.push({
                        label: targetLayer.muted ? 'Unmute track' : 'Mute track',
                        action: () => {
                            pushUndo();
                            targetLayer.muted = !targetLayer.muted;
                            syncGenAudio();
                            commitLayers();
                        },
                    });
                }
                items.push(
                    {
                        label: 'Remove layer',
                        action: () => {
                            pushUndo();
                            layers = layers.filter((l) => String(l.id) !== String(targetLayer.id));
                            if (selectedLayerId === targetLayer.id) selectedLayerId = null;
                            if (selectedAudioId === targetLayer.id) selectedAudioId = null;
                            commitLayers();
                        },
                    },
                    { separator: true },
                    addLayerMenuItem,
                    ...exportMenuItems,
                );
                openContextMenu(e.clientX, e.clientY, items, el);
                return;
            }
        }
        const audioRow = e.target.closest('[data-tl-audio]');
        if (audioRow) {
            const items = [
                { label: currentAudio?.url ? 'Replace audio track...' : 'Attach audio track...', action: () => audioFileInput?.click() },
                addLayerMenuItem,
            ];
            if (currentAudio?.url && onRemoveAudio) {
                items.push({
                    label: 'Remove audio track',
                    action: async () => {
                        const ok = await onRemoveAudio();
                        if (ok === false) return;
                        if (audioEl) { try { audioEl.pause(); audioEl.src = ''; } catch {} audioEl = null; }
                        currentAudio = null;
                        audioDur = 0;
                        refreshScaleAndRender();
                    },
                });
            }
            openContextMenu(e.clientX, e.clientY, [...items, ...exportMenuItems], el);
            return;
        }
        const block = e.target.closest('[data-tl-clip], [data-tl-cap]');
        const snapToggle = { label: 'Snap to edges (hold Option to bypass)', checked: snapEnabled, action: () => { snapEnabled = !snapEnabled; } };
        const rippleToggle = { label: 'Ripple trim', checked: rippleEnabled, action: () => { rippleEnabled = !rippleEnabled; } };
        if (block) {
            const idx = Number(block.dataset.tlClip ?? block.dataset.tlCap);
            const clip = clips[idx];
            if (!clip) return;
            selectClip(idx);
            const playheadInside = time > clip.start + MIN_CLIP_SECONDS && time < clip.end - MIN_CLIP_SECONDS;
            const clickInside = clickTime > clip.start + MIN_CLIP_SECONDS && clickTime < clip.end - MIN_CLIP_SECONDS;
            const splitTarget = playheadInside ? time : (clickInside ? clickTime : null);
            const canLeft = idx > 0 && clips[idx - 1].board === clip.board;
            const canRight = idx < clips.length - 1 && clips[idx + 1].board === clip.board;
            const items = [];
            if (onOpenShot) items.push({ label: 'Edit shot', action: () => openShot(idx, captionsRow.querySelector(`[data-tl-cap="${idx}"]`)) });
            if (onSplitClip) items.push({ label: playheadInside ? 'Split at playhead' : 'Split here', disabled: splitTarget == null, title: splitTarget == null ? 'Clip is too short to split here' : '', action: () => splitClipAt(clip, splitTarget) });
            if (onReorderClips) {
                items.push({ label: 'Move left', disabled: !canLeft, action: () => reorderSelected(-1) });
                items.push({ label: 'Move right', disabled: !canRight, action: () => reorderSelected(1) });
            }
            items.push({ separator: true }, addLayerMenuItem, { label: 'Add marker here', action: () => addMarkerAtTime(clickTime) }, snapToggle, rippleToggle, ...exportMenuItems);
            openContextMenu(e.clientX, e.clientY, items, captionsRow.querySelector(`[data-tl-cap="${idx}"]`) || el);
            return;
        }
        openContextMenu(e.clientX, e.clientY, [
            addLayerMenuItem,
            { label: 'Add marker here', action: () => addMarkerAtTime(clickTime) },
            { separator: true },
            snapToggle,
            rippleToggle,
            ...exportMenuItems,
        ], el);
    });

    // Pointer interaction on track: trim handles, layer drag/trim, clip select, or playhead scrub
    let dragRafId = null;
    const scheduleDragPaint = () => {
        if (dragRafId) return;
        dragRafId = requestAnimationFrame(() => {
            dragRafId = null;
            renderTracks();
            paint();
            syncGenAudio();
        });
    };
    track.addEventListener('pointerdown', (e) => {
        const isHfStepBtn = Boolean(e.target.closest('[data-tl-hf-step-idx]'));
        if (e.button !== 0 || (e.target.closest('button') && !isHfStepBtn)) return;
        const layerTrim = e.target.closest('[data-tl-layer-trim]');
        if (layerTrim) {
            const lid = layerTrim.dataset.tlLayerTrimId;
            const layer = layers.find((l) => String(l.id) === String(lid));
            if (layer) {
                e.preventDefault();
                e.stopPropagation();
                if (playing) stop();
                selectedLayerId = layer.id;
                selectedStepIndex = null;
                if (isAudioLayer(layer)) selectAudioClip(layer.id);
                const span = isAudioLayer(layer) ? audioSpan(layer) : layerSpan(layer, 2);
                const snap = snapshotState();
                dragEdit = {
                    mode: layerTrim.dataset.tlLayerTrim === 'l' ? 'layer-trim-l' : 'layer-trim-r',
                    layerId: layer.id,
                    pointerId: e.pointerId,
                    origStart: span.start,
                    origEnd: span.end,
                    origDuration: span.duration,
                    origSourceStart: Number(layer.kind === 'hyperframe' ? layer.in_offset : layer.source_start) || 0,
                    moved: false,
                    snap,
                };
                track.setPointerCapture?.(e.pointerId);
                renderTracks();
                syncStageOverlays();
                return;
            }
        }
        const layerMove = e.target.closest('[data-tl-layer-move]');
        if (layerMove) {
            const lid = layerMove.dataset.tlLayerMove;
            const layer = layers.find((l) => String(l.id) === String(lid));
            if (layer) {
                if (!isHfStepBtn) {
                    e.preventDefault();
                    e.stopPropagation();
                }
                if (playing) stop();
                selectedLayerId = layer.id;
                selectedStepIndex = null;
                if (isAudioLayer(layer)) selectAudioClip(layer.id);
                const span = isAudioLayer(layer) ? audioSpan(layer) : layerSpan(layer, 2);
                const snap = snapshotState();
                dragEdit = {
                    mode: 'layer-move',
                    layerId: layer.id,
                    pointerId: e.pointerId,
                    grabOffset: timeAt(e.clientX) - span.start,
                    origStart: span.start,
                    origEnd: span.end,
                    origDuration: span.duration,
                    moved: false,
                    snap,
                };
                if (!isHfStepBtn) track.setPointerCapture?.(e.pointerId);
                renderTracks();
                syncStageOverlays();
                return;
            }
        }
        const handle = e.target.closest('[data-tl-trim]');
        if (handle) {
            e.preventDefault();
            e.stopPropagation();
            if (playing) stop();
            const idx = Number(handle.dataset.tlClipIdx);
            selectClip(idx);
            const snap = snapshotState();
            dragEdit = {
                mode: handle.dataset.tlTrim === 'l' ? 'trim-l' : 'trim-r',
                index: idx,
                pointerId: e.pointerId,
                origClips: clips.map((c) => ({ start: c.start, end: c.end, duration: c.duration })),
                snap,
            };
            track.setPointerCapture?.(e.pointerId);
            return;
        }
        const audioClipEl = e.target.closest('[data-tl-gen-audio-id]');
        if (audioClipEl) selectAudioClip(audioClipEl.dataset.tlGenAudioId);
        const clipEl = e.target.closest('[data-tl-clip]');
        const idx = clipEl ? Number(clipEl.dataset.tlClip) : -1;
        if (idx >= 0) selectClip(idx);
        e.preventDefault();
        if (playing) stop();
        scrubbing = e.pointerId;
        track.setPointerCapture?.(e.pointerId);
        seek(timeAt(e.clientX), clips[idx]);
        el.focus({ preventScroll: true });
    });

    track.addEventListener('pointermove', (e) => {
        if (dragEdit && dragEdit.pointerId === e.pointerId) {
            const rawT = timeAt(e.clientX);
            const pxPerSec = (track.clientWidth || 1) / Math.max(0.1, projectDuration);
            const snapThresh = 10 / Math.max(1, pxPerSec);
            if (dragEdit.mode.startsWith('layer-')) {
                const layer = layers.find((l) => String(l.id) === String(dragEdit.layerId));
                if (!layer) return;
                let guide = null;
                if (dragEdit.mode === 'layer-move') {
                    let candStart = Math.max(0, snapFrame(rawT - dragEdit.grabOffset));
                    if (snapEnabled && !e.altKey) {
                        const pts = buildSnapPoints(-1, dragEdit.layerId);
                        const hitStart = findClosestTimelineSnap(candStart, pts, snapThresh);
                        const hitEnd = findClosestTimelineSnap(candStart + dragEdit.origDuration, pts, snapThresh);
                        if (hitStart && (!hitEnd || Math.abs(hitStart.time - candStart) <= Math.abs(hitEnd.time - (candStart + dragEdit.origDuration)))) {
                            candStart = hitStart.time;
                            guide = hitStart.time;
                        } else if (hitEnd) {
                            candStart = Math.max(0, round2(hitEnd.time - dragEdit.origDuration));
                            guide = hitEnd.time;
                        }
                    }
                    if (Math.abs(candStart - dragEdit.origStart) >= 0.005) dragEdit.moved = true;
                    layer.start = round2(Math.max(0, candStart));
                    layer.duration = dragEdit.origDuration;
                } else if (dragEdit.mode === 'layer-trim-l') {
                    let snappedT = snapFrame(rawT);
                    if (snapEnabled && !e.altKey) {
                        const hit = findClosestTimelineSnap(rawT, buildSnapPoints(-1, dragEdit.layerId), snapThresh);
                        if (hit) { snappedT = hit.time; guide = hit.time; }
                    }
                    const nextStart = round2(Math.max(0, Math.min(dragEdit.origEnd - MIN_CLIP_SECONDS, snappedT)));
                    const delta = round2(nextStart - dragEdit.origStart);
                    layer.start = nextStart;
                    layer.duration = round2(Math.max(MIN_CLIP_SECONDS, dragEdit.origEnd - nextStart));
                    if (layer.kind === 'hyperframe') {
                        layer.in_offset = round2(Math.max(0, dragEdit.origSourceStart + delta));
                    } else if (isAudioLayer(layer) || isCaptionLayer(layer)) {
                        layer.source_start = Math.max(0, Math.round((dragEdit.origSourceStart + delta) * 1000) / 1000);
                    }
                    if (Math.abs(delta) >= 0.005) dragEdit.moved = true;
                } else {
                    let snappedT = snapFrame(rawT);
                    if (snapEnabled && !e.altKey) {
                        const hit = findClosestTimelineSnap(rawT, buildSnapPoints(-1, dragEdit.layerId), snapThresh);
                        if (hit) { snappedT = hit.time; guide = hit.time; }
                    }
                    const nextEnd = round2(Math.max(dragEdit.origStart + MIN_CLIP_SECONDS, snappedT));
                    layer.duration = round2(nextEnd - dragEdit.origStart);
                    if (Math.abs(layer.duration - dragEdit.origDuration) >= 0.005) dragEdit.moved = true;
                }
                showSnapGuide(guide);
                scheduleDragPaint();
                return;
            }
            const idx = dragEdit.index;
            const orig = dragEdit.origClips[idx];
            let snappedT = snapFrame(rawT);
            let guide = null;
            if (snapEnabled && !e.altKey) {
                const hit = findClosestTimelineSnap(rawT, buildSnapPoints(idx), snapThresh);
                if (hit) { snappedT = hit.time; guide = hit.time; }
            }
            showSnapGuide(guide);
            // Restore snapshot before applying current drag delta so ripple stays deterministic
            clips.forEach((c, i) => {
                c.start = dragEdit.origClips[i].start;
                c.end = dragEdit.origClips[i].end;
                c.duration = dragEdit.origClips[i].duration;
                if (dragEdit.origClips[i].source_start != null) c.source_start = dragEdit.origClips[i].source_start;
                if (dragEdit.origClips[i].boardOffset != null) c.boardOffset = dragEdit.origClips[i].boardOffset;
            });
            if (dragEdit.mode === 'trim-l') {
                const nextStart = Math.max(clips[idx].boardOffset || 0, Math.min(orig.end - MIN_CLIP_SECONDS, snappedT));
                if (clips[idx].media_path) {
                    const origSrc = Number(orig.source_start) || 0;
                    clips[idx].source_start = round2(Math.max(0, origSrc + (nextStart - orig.start)));
                }
                applyClipBounds(idx, nextStart, orig.end, { ripple: false, commit: false });
            } else {
                const nextEnd = Math.max(orig.start + MIN_CLIP_SECONDS, snappedT);
                applyClipBounds(idx, orig.start, nextEnd, { ripple: rippleEnabled, commit: false });
            }
            return;
        }
        if (scrubbing === e.pointerId) seek(timeAt(e.clientX));
    });

    const endPointer = (e) => {
        if (dragEdit && dragEdit.pointerId === e.pointerId) {
            showSnapGuide(null);
            const preSnap = dragEdit.snap;
            if (dragEdit.mode.startsWith('layer-')) {
                const moved = dragEdit.moved;
                const layerId = dragEdit.layerId;
                dragEdit = null;
                if (moved) {
                    if (preSnap) { undoStack.push(preSnap); if (undoStack.length > 50) undoStack.shift(); redoStack.length = 0; }
                    refreshScaleAndRender();
                    onLayersChange?.(layers);
                } else {
                    const clickedLayer = layers.find((l) => String(l.id) === String(layerId));
                    if (clickedLayer && !isAudioLayer(clickedLayer)) {
                        const sp = layerSpan(clickedLayer, 2);
                        if (time < sp.start - 0.01 || time >= sp.end - 0.01) {
                            seek(Math.min(sp.end - 0.1, sp.start + Math.min(0.6, sp.duration * 0.4)));
                            keepPlayheadVisible();
                        } else {
                            syncStageOverlays();
                        }
                        onSelectLayer?.(clickedLayer, { stepIndex: null, step: null, time });
                    }
                }
                return;
            }
            const changed = [];
            clips.forEach((c, i) => {
                const o = dragEdit.origClips[i];
                if (Math.abs(c.start - o.start) >= 0.005 || Math.abs(c.end - o.end) >= 0.005) changed.push(i);
            });
            dragEdit = null;
            if (changed.length) {
                if (preSnap) { undoStack.push(preSnap); if (undoStack.length > 50) undoStack.shift(); redoStack.length = 0; }
                persistChangedClips(changed);
            }
            return;
        }
        if (scrubbing === e.pointerId) scrubbing = null;
    };
    track.addEventListener('pointerup', endPointer);
    track.addEventListener('pointercancel', endPointer);
    scroll.addEventListener('scroll', drawRuler, { passive: true });
    scroll.addEventListener('wheel', (e) => {
        if (!(e.ctrlKey || e.metaKey)) return;
        e.preventDefault();
        const factor = e.deltaY < 0 ? 1.2 : 1 / 1.2;
        applyZoom(Math.max(minZoom, zoom * factor), timeAt(e.clientX));
    }, { passive: false });

    const timelineKeys = (e) => {
        if (e.defaultPrevented || e.altKey || e.isComposing || !el.isConnected || !el.getClientRects().length) return;
        if (!el.contains(e.target) && e.target !== document.body) return;
        if (e.target.isContentEditable || e.target.closest('input, textarea, select, [role="menu"]')) return;
        if (e.target === document.body) {
            const visible = node => node.getClientRects().length > 0;
            if (Array.from(document.querySelectorAll('.shot-tl')).find(visible) !== el) return;
            if (Array.from(document.querySelectorAll('dialog[open], [aria-modal="true"]')).some(node => visible(node) && !node.contains(el))) return;
        }
        if (e.metaKey || e.ctrlKey) {
            const k = e.key.toLowerCase();
            if (k === 'z') {
                e.preventDefault();
                if (e.shiftKey) redo(); else undo();
            } else if (k === 'y' && e.ctrlKey) {
                e.preventDefault();
                redo();
            }
            return;
        }
        if (e.key === ' ' || e.key === 'Enter') {
            if (e.target.closest('button') && e.target.matches(':focus-visible')) return;
            e.preventDefault();
            if (e.repeat) return;
            if (e.key === ' ' || (!playing && atPlaybackEnd(time, playbackEnd(), FPS))) togglePlayback();
            else { stop(); seek(0); keepPlayheadVisible(); }
            return;
        }
        if (!el.contains(e.target)) return;
        if (e.shiftKey && (e.key === 'PageUp' || e.key === 'PageDown')) {
            e.preventDefault();
            if (!e.repeat) reorderSelected(e.key === 'PageUp' ? -1 : 1);
        }
        else if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') { e.preventDefault(); step((e.key === 'ArrowLeft' ? -1 : 1) * (e.shiftKey ? FPS : 1)); }
        else if (e.key === 'Home') { e.preventDefault(); if (playing) stop(); seek(0); keepPlayheadVisible(); }
        else if (e.key === 'End') { e.preventDefault(); if (playing) stop(); seek(playbackEnd()); keepPlayheadVisible(); }
        else if (e.key === 'm' || e.key === 'M') { e.preventDefault(); addMarkerAtTime(time); }
        else if (e.key === 'f' || e.key === 'F') { e.preventDefault(); toggleFullscreen(); }
        else if (e.key === 's' || e.key === 'S') { e.preventDefault(); splitAtPlayhead(); }
        else if (e.key === 'k' || e.key === 'K') { e.preventDefault(); if (playing) stop(); }
        else if (e.key === 'j' || e.key === 'J') { e.preventDefault(); if (playing) stop(); step(-FPS); }
        else if (e.key === 'l' || e.key === 'L') { e.preventDefault(); if (!playing) togglePlayback(); else step(FPS); }
        else if (e.key === '-' || e.key === '_') { e.preventDefault(); applyZoom(Math.max(minZoom, zoom / 1.25), time); }
        else if (e.key === '=' || e.key === '+') { e.preventDefault(); applyZoom(zoom * 1.25, time); }
        else if ((e.key === 'Delete' || e.key === 'Backspace') && selectedLayerId) {
            e.preventDefault();
            const target = layers.find((l) => String(l.id) === String(selectedLayerId));
            if (target) {
                pushUndo();
                layers = layers.filter((l) => String(l.id) !== String(selectedLayerId));
                selectedLayerId = null;
                refreshScaleAndRender();
                onLayersChange?.(layers);
            }
        }
    };
    document.addEventListener('keydown', timelineKeys, { signal: ac.signal });
    document.addEventListener('fullscreenchange', syncFullscreenUi, { signal: ac.signal });

    const resize = typeof ResizeObserver === 'function' ? new ResizeObserver(() => { drawRuler(); fitStage(); paint(); }) : null;
    resize?.observe(scroll);
    resize?.observe(stageOverlays.parentElement);
    fitStage();

    renderTracks();
    renderBin();
    applyZoom(zoom, 0);
    if (Number.isFinite(Number(initialTime)) && Number(initialTime) > 0) {
        seek(Number(initialTime));
        keepPlayheadVisible();
    } else {
        paint();
    }

    return {
        getState: () => ({
            time,
            total,
            fps: FPS,
            selectedLayerId,
            selectedStepIndex,
            layers: layers.map((l) => ({ ...l })),
            clips: clips.map((c) => ({ ...c })),
        }),
        reviewCurrent(instruction) {
            const active = layers.filter(l => time >= l.start && time < layerSpan(l).end && (l.steps || l.kind === 'text' || l.kind === 'card' || isCaptionLayer(l) || (l.kind === 'audio' && Array.isArray(l.lines) && l.lines.length)));
            const layer = active.find(l => l.id === selectedLayerId) || active.find(l => l.steps) || active[0];
            if (layer) return review(layer, time, instruction);
            throw Error('Select a guide, card, caption, or voice layer first.');
        },
        el, clips, total, exportMp4: triggerExportMp4,
        seekTo: (t) => { if (playing) stop(); seek(t); keepPlayheadVisible(); },
        undo,
        redo,
        getSceneSpans: () => computeSceneSpans(scenesList, clips),
        setScenes(nextScenes) {
            scenesList = Array.isArray(nextScenes) ? nextScenes.map((s) => ({ ...s })) : [];
            renderTracks();
            paint();
        },
        playScene(sceneId) {
            const span = computeSceneSpans(scenesList, clips).find((s) => s.id === sceneId);
            if (!span) return false;
            stop();
            selectClip(span.firstClipIndex);
            seek(span.start, clips[span.firstClipIndex]);
            keepPlayheadVisible();
            sceneStopAt = span.end;
            play();
            return true;
        },
        setAudio(info) {
            if (!info?.url) return;
            attachAudioElement(info);
            syncPrevizMute();
            refreshScaleAndRender();
        },
        setPrevizVideo(info, { switchToPreviz = false } = {}) {
            if (!info?.url || !previzVideo) {
                previzInfo = null;
                if (previzVideo) {
                    try { previzVideo.pause(); } catch {}
                    previzVideo.removeAttribute('src');
                    previzVideo.hidden = true;
                }
                syncPreviewModeDock();
                if (previewMode === 'previz') setPreviewMode('stills');
                return;
            }
            previzInfo = { ...info };
            if (previzVideo.getAttribute('src') !== info.url) {
                previzVideo.src = info.url;
            }
            syncPreviewModeDock();
            syncPrevizMute();
            if (switchToPreviz || previewMode === 'previz') {
                setPreviewMode('previz');
            }
        },
        setFinalVideo(info, { switchToFinal = false } = {}) {
            if (!info?.url || !finalVideo) {
                finalInfo = null;
                if (finalVideo) {
                    try { finalVideo.pause(); } catch {}
                    finalVideo.removeAttribute('src');
                    finalVideo.hidden = true;
                }
                syncPreviewModeDock();
                if (previewMode === 'final') setPreviewMode('stills');
                return;
            }
            finalInfo = { ...info };
            if (finalVideo.getAttribute('src') !== info.url) {
                finalVideo.src = info.url;
            }
            syncPreviewModeDock();
            syncPrevizMute();
            renderTracks();
            if (switchToFinal || previewMode === 'final') {
                setPreviewMode('final');
            }
        },
        setQaPins(pins, { onPinClick = null } = {}) {
            qaPins = Array.isArray(pins) ? pins : [];
            onQaPinClick = typeof onPinClick === 'function' ? onPinClick : null;
            renderTracks();
        },
        setProjectMedia(nextMedia) {
            mediaState = {
                items: Array.isArray(nextMedia?.items) ? nextMedia.items : [],
                hyperframes: Array.isArray(nextMedia?.hyperframes) ? nextMedia.hyperframes : [],
                blend_files: Array.isArray(nextMedia?.blend_files) ? nextMedia.blend_files : (mediaState?.blend_files || []),
            };
            renderBin();
        },
        getExportPayload: buildExportPayload,
        setFrames(stillsByClip) {
            for (const [index, stills] of stillsByClip.entries()) {
                images[index] = stills;
                for (const { src } of stills) new Image().src = src;
            }
            renderTracks();
            paint();
        },
        destroy() {
            closeContextMenu();
            document.querySelector('.shot-tl-add-layer-menu')?.remove();
            ac.abort();
            contextMenu.remove();
            stop(); resize?.disconnect();
            if (audioEl) { releaseMediaEl(audioEl); audioEl = null; }
            if (clipVideo) { releaseMediaEl(clipVideo); }
            if (previzVideo) { releaseMediaEl(previzVideo); }
            if (finalVideo) { releaseMediaEl(finalVideo); }
            stageOverlays?.querySelectorAll('video').forEach((v) => releaseMediaEl(v));
            genAudio.forEach((entry) => releaseMediaEl(entry.el));
            genAudio.clear();
            vttCache.clear();
            waveformCache.clear();
            el.remove();
        },
    };
}
