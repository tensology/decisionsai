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
import { openLayerEditor, openLayerMenu, sanitizeSvgOrHtml } from './layer-editor.js?v=20261214-p4';

const FPS = TIMELINE_FRAME_RATE;
const MIN_CLIP_SECONDS = 0.2;
const ZOOM_STEP = 1.25;
const LABEL_W = 96;
export const DEFAULT_END_HOLD = 0.14;
const FADE_FRACTION = 0.4;
const MAX_DISSOLVE_SECONDS = 0.24;
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const snapFrame = (t) => Math.round(t * FPS) / FPS;
const round2 = (n) => Math.round((Number(n) || 0) * 100) / 100;

// MM:SS:FF at the Cut Room frame rate.
export function frameTimecode(seconds) {
    const t = Math.max(0, Number(seconds) || 0);
    const frame = Math.min(FPS - 1, Math.round((t - Math.floor(t)) * FPS));
    return `${formatClock(t)}:${String(frame).padStart(2, '0')}`;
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
    onCreateHyperframe = null,
    onExportMp4 = null,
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
    onSelectAudioClip = null,
    onSelectScene = null,
    resolveAudioUrl = null,
    initialIndex = null,
} = {}) {
    let { clips, duration: contentEnd } = layoutShots(shots);
    const targetSec = Number.isFinite(Number(targetDuration)) && Number(targetDuration) > 0 ? round2(targetDuration) : null;
    let markers = normalizeTimelineMarkers(initialMarkers);
    let layers = Array.isArray(initialLayers) ? initialLayers.map((l) => ({ ...l })) : [];
    let scenesList = Array.isArray(initialScenes) ? initialScenes.map((s) => ({ ...s })) : [];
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
    const isAudioEffectiveMuted = (layer) => Boolean(muted || layer.muted || (soloAudioId && layer.id !== soloAudioId));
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
                waveformCache.set(rel, data.peaks);
                renderTracks();
            })
            .catch(() => {});
        return null;
    };
    const waveformSvgHtml = (peaks) => {
        if (!Array.isArray(peaks) || !peaks.length) return '';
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
        const duration = Math.max(MIN_CLIP_SECONDS, Number(layer.duration) || fallbackDur);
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

    const attachGenAudio = () => {
        const activeIds = new Set();
        for (const layer of layers.filter(isAudioLayer)) {
            activeIds.add(layer.id);
            const url = resolveAnyAudioUrl(layer);
            const existing = genAudio.get(layer.id);
            if (!url) continue;
            if (existing && existing.url === url) {
                existing.el.muted = Boolean(muted || layer.muted);
                continue;
            }
            if (existing) { try { existing.el.pause(); existing.el.src = ''; } catch {} }
            const element = new Audio(url);
            element.preload = 'auto';
            element.muted = Boolean(muted || layer.muted);
            const entry = { el: element, url, duration: 0 };
            element.addEventListener('loadedmetadata', () => {
                if (genAudio.get(layer.id) !== entry || !Number.isFinite(element.duration) || element.duration <= 0) return;
                entry.duration = round2(element.duration);
                if (!(Number(layer.duration) > 0)) refreshScaleAndRender();
            });
            genAudio.set(layer.id, entry);
        }
        for (const [id, entry] of [...genAudio.entries()]) {
            if (!activeIds.has(id)) {
                try { entry.el.pause(); entry.el.src = ''; } catch {}
                genAudio.delete(id);
            }
        }
    };
    attachGenAudio();

    const syncGenAudio = () => {
        for (const layer of layers.filter(isAudioLayer)) {
            const entry = genAudio.get(layer.id);
            if (!entry) continue;
            const a = entry.el;
            const { start, end, duration } = audioSpan(layer);
            const isMuted = isAudioEffectiveMuted(layer);
            a.muted = isMuted;
            if (time < start - 1e-6 || time >= end - 1e-6) { if (!a.paused) a.pause(); continue; }
            const localT = time - start;
            const baseVol = Math.max(0, Math.min(1, Number(layer.volume ?? 1)));
            const fadeIn = Math.max(0, Number(layer.fade_in) || 0);
            const fadeOut = Math.max(0, Number(layer.fade_out) || 0);
            let env = 1;
            if (fadeIn > 0 && localT < fadeIn) env = Math.min(env, localT / fadeIn);
            if (fadeOut > 0 && localT > duration - fadeOut) env = Math.min(env, Math.max(0, (duration - localT) / fadeOut));
            try { a.volume = Math.max(0, Math.min(1, baseVol * env)); } catch {}
            const srcOffset = Math.max(0, Number(layer.source_start) || 0) + localT;
            const targetTime = a.duration ? Math.min(Math.max(0, a.duration - 0.02), srcOffset) : srcOffset;
            try {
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
        <div class="shot-tl-preview">
            <img data-tl-frame alt="" hidden>
            <img data-tl-next-image alt="" aria-hidden="true" hidden>
            <video data-tl-clip-video playsinline preload="auto" hidden aria-label="Shot video preview"></video>
            <video data-tl-previz-video playsinline preload="auto" muted hidden aria-label="Blender previz preview"></video>
            <div class="shot-tl-stage-overlays" data-tl-stage-overlays aria-label="Stage overlays">
                <div class="shot-tl-stage-guide-x" data-tl-stage-guide-x hidden></div>
                <div class="shot-tl-stage-guide-y" data-tl-stage-guide-y hidden></div>
            </div>
            <p class="shot-tl-vtt-caption" data-tl-vtt-caption hidden></p>
            <p class="shot-tl-noimage" data-tl-noimage hidden>No image for this shot yet</p>
            <div class="erd-dock erd-dock-right shot-tl-preview-mode" data-tl-preview-mode hidden role="group" aria-label="Preview source">
                <button type="button" class="erd-dock-button" data-tl-mode="stills" aria-pressed="true">Program</button>
                <button type="button" class="erd-dock-button" data-tl-mode="previz" aria-pressed="false">Previz</button>
            </div>
            <div class="erd-dock erd-dock-left shot-tl-transport" role="group" aria-label="Playback">
                <button type="button" class="erd-dock-button" data-tl-prev aria-label="Previous shot" title="Previous shot"><svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M2.5 3h1.8v10H2.5zM13 3v10L5 8z"/></svg></button>
                <button type="button" class="erd-dock-button" data-tl-play aria-label="Play" title="Play (Space)"><svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M4 2.5v11L13 8z"/></svg><svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M3 3h3.5v10H3zm6.5 0H13v10H9.5z"/></svg></button>
                <button type="button" class="erd-dock-button" data-tl-next aria-label="Next shot" title="Next shot"><svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M11.7 3h1.8v10h-1.8zM3 3v10l8-5z"/></svg></button>
                <span class="erd-dock-divider"></span>
                <span class="shot-tl-time" title="Enter returns to the start" data-tl-time aria-live="off"></span>
                <span class="erd-dock-divider" data-tl-mute-divider hidden></span>
                <button type="button" class="erd-dock-button" data-tl-mute aria-pressed="false" aria-label="Mute audio" title="Mute audio" hidden><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 6.2h2.6l3.4-3v9.6l-3.4-3H2.5z" fill="currentColor" stroke="none"/><path d="M10.8 5.6a3.4 3.4 0 0 1 0 4.8M12.6 3.8a6 6 0 0 1 0 8.4"/></svg><svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2.5 6.2h2.6l3.4-3v9.6l-3.4-3H2.5z" fill="currentColor" stroke="none"/><path d="M10.5 5.8l3.5 4.4M14 5.8l-3.5 4.4"/></svg></button>
            </div>
        </div>
        <input type="file" accept="audio/*,.mp3,.wav,.m4a,.ogg" data-tl-audio-file hidden>
        <div class="shot-tl-stage">
            <div class="shot-tl-scroll" data-tl-scroll>
                <div class="shot-tl-timeline-wrap" data-tl-timeline-wrap>
                    <div class="shot-tl-track-labels" data-tl-track-labels aria-hidden="true"></div>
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
    const scroll = $('[data-tl-scroll]'), trackLabels = $('[data-tl-track-labels]'), track = $('[data-tl-track]'), ruler = $('[data-tl-ruler]'), scenesLayer = $('[data-tl-scenes]');
    const markersLayer = $('[data-tl-markers]'), framesRow = $('[data-tl-frames]'), captionsRow = $('[data-tl-captions]');
    const playhead = $('[data-tl-playhead]'), snapGuide = $('[data-tl-snap-guide]');
    const frameImg = $('[data-tl-frame]'), noImage = $('[data-tl-noimage]');
    const nextImage = $('[data-tl-next-image]');
    const clipVideo = $('[data-tl-clip-video]');
    const stageOverlays = $('[data-tl-stage-overlays]');
    const vttCaptionEl = $('[data-tl-vtt-caption]');
    const previzVideo = $('[data-tl-previz-video]'), previewModeDock = $('[data-tl-preview-mode]');
    let previewMode = 'stills';
    let previzInfo = null;
    const syncPrevizMute = () => {
        if (!previzVideo) return;
        previzVideo.muted = Boolean(audioEl || genAudio.size || muted);
    };
    const setPreviewMode = (mode) => {
        const canPreviz = Boolean(previzInfo?.url && previzVideo?.getAttribute('src'));
        previewMode = mode === 'previz' && canPreviz ? 'previz' : 'stills';
        previewModeDock?.querySelectorAll('[data-tl-mode]').forEach((btn) => {
            btn.setAttribute('aria-pressed', String(btn.dataset.tlMode === previewMode));
        });
        if (previewMode !== 'previz' && previzVideo) {
            try { previzVideo.pause(); } catch {}
        }
        syncPrevizMute();
        paint();
    };
    previewModeDock?.addEventListener('click', (e) => {
        const btn = e.target.closest('[data-tl-mode]');
        if (!btn) return;
        e.stopPropagation();
        setPreviewMode(btn.dataset.tlMode);
    });
    const pct = (t) => `${(t / projectDuration) * 100}%`;

    const buildSnapPoints = (excludeIdx = -1) => {
        const pts = [{ time: 0, track: 'timeline', id: 'start', edge: 'start' }];
        if (targetSec != null) pts.push({ time: targetSec, track: 'target', id: 'target', edge: 'end' });
        if (time > 0) pts.push({ time, track: 'playhead', id: 'playhead', edge: 'playhead' });
        for (const m of markers) pts.push({ time: m.time, track: 'marker', id: m.id, edge: 'start' });
        clips.forEach((c, i) => {
            if (i === excludeIdx) return;
            pts.push({ time: c.start, track: 'shot', id: `s-${i}`, edge: 'start' });
            pts.push({ time: c.end, track: 'shot', id: `s-${i}`, edge: 'end' });
        });
        return pts;
    };

    const showSnapGuide = (guideTime) => {
        if (guideTime == null) { snapGuide.hidden = true; return; }
        snapGuide.style.left = pct(guideTime);
        snapGuide.dataset.label = formatTimelineSnapTime(guideTime);
        snapGuide.hidden = false;
    };

    const renderTracks = () => {
        const layerRows = trackLayers();
        const audioLayerList = layers.filter(isAudioLayer);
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
            const label = c.caption || `Shot ${i + 1}`;
            return `<button type="button" class="shot-tl-cap${i === selectedIndex ? ' is-selected' : ''}${i === shownIndex ? ' is-current' : ''}" data-tl-cap="${i}" style="left:${pct(c.start)};width:${pct(c.duration)}" title="${esc(c.note || label)}" aria-label="${esc(`Shot ${i + 1}: ${label}, ${frameTimecode(c.start)} to ${frameTimecode(c.end)}`)}">${esc(label)}</button>`;
        }).join('');
        const extraLayersEl = $('[data-tl-extra-layers]');
        if (extraLayersEl) {
            extraLayersEl.innerHTML = layerRows.map((layer) => {
                const { start, end, duration } = layerSpan(layer, 2);
                const kind = layer.kind || 'text';
                const laneName = layer.lane || (kind === 'hyperframe' ? 'HyperFrame' : kind === 'captions' ? 'Captions' : kind.charAt(0).toUpperCase() + kind.slice(1));
                const label = layer.name || layer.text || layer.composition_slug || layer.slug || layer.media_path || laneName;
                const sel = layer.id === selectedLayerId ? ' is-selected' : '';
                return `<div class="shot-tl-row shot-tl-overlay-row" data-tl-layer-id="${esc(layer.id)}">
                    <div class="shot-tl-overlay-clip is-kind-${esc(kind)}${sel}" data-tl-layer-move="${esc(layer.id)}" style="left:${pct(start)};width:${pct(duration)}" title="${esc(`${label} (${start.toFixed(2)}s-${end.toFixed(2)}s) - Double-click to edit, drag to move`)}">
                        <span class="shot-tl-handle shot-tl-handle-l" data-tl-layer-trim="l" data-tl-layer-trim-id="${esc(layer.id)}" title="Trim layer start"></span>
                        <span class="shot-tl-layer-label">${esc(label)}</span>
                        <span class="shot-tl-handle shot-tl-handle-r" data-tl-layer-trim="r" data-tl-layer-trim-id="${esc(layer.id)}" title="Trim layer duration"></span>
                    </div>
                </div>`;
            }).join('');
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
            genAudioRows.innerHTML = audioLayerList.map((layer) => {
                const { start, end, duration } = audioSpan(layer);
                const title = layer.name || 'Audio stem';
                const volPct = layer.volume != null ? Math.round(Number(layer.volume) * 100) : 100;
                const effMuted = isAudioEffectiveMuted(layer);
                const badge = layer.muted ? ' [muted]' : (soloAudioId === layer.id ? ' [solo]' : (volPct !== 100 ? ` · ${volPct}%` : ''));
                const sel = (layer.id === selectedAudioId || layer.id === selectedLayerId) ? ' is-selected' : '';
                const peaks = ensureWaveform(layer);
                const waveHtml = peaks ? waveformSvgHtml(peaks) : '';
                return `<div class="shot-tl-row shot-tl-audio" data-tl-gen-audio-row="${esc(layer.id)}" data-tl-layer-id="${esc(layer.id)}">
                    <div class="shot-tl-audio-clip shot-tl-gen-audio-clip${sel}${effMuted ? ' is-muted' : ''}" data-tl-gen-audio-id="${esc(layer.id)}" data-tl-layer-move="${esc(layer.id)}" style="left:${pct(start)};width:${pct(duration)}" title="${esc(`${title}: ${start.toFixed(2)}s-${end.toFixed(2)}s (Double-click to edit)`)}">
                        ${waveHtml}
                        <span class="shot-tl-handle shot-tl-handle-l" data-tl-layer-trim="l" data-tl-layer-trim-id="${esc(layer.id)}" title="Trim audio start"></span>
                        <span class="shot-tl-layer-label">&#9835; ${esc(title)}${esc(badge)} · ${start.toFixed(2)}-${end.toFixed(2)}s</span>
                        <span class="shot-tl-handle shot-tl-handle-r" data-tl-layer-trim="r" data-tl-layer-trim-id="${esc(layer.id)}" title="Trim audio end"></span>
                    </div>
                </div>`;
            }).join('');
        }
        const hasAudio = Boolean(currentAudio?.url || genAudio.size || hasShotVideoAudio);
        const muteBtn = $('[data-tl-mute]');
        const muteDivider = $('[data-tl-mute-divider]');
        if (muteBtn) muteBtn.hidden = !hasAudio;
        if (muteDivider) muteDivider.hidden = !hasAudio;
        markersLayer.innerHTML = markers.map((m) => `<button type="button" class="shot-tl-marker" data-tl-marker-id="${esc(m.id)}" style="left:${pct(m.time)}" title="${esc(m.title || 'Beat marker')} (${formatTimelineSnapTime(m.time)}) - Right-click for options"><span></span></button>`).join('');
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
                ...layerRows.map((l) => ({
                    cls: 'is-overlay',
                    label: l.lane || (l.kind === 'hyperframe' ? 'HyperFrame' : l.kind === 'captions' ? 'Captions' : l.kind || 'Layer'),
                })),
                ...(audioRow && !audioRow.hidden ? [{ cls: 'is-audio', label: 'Audio' }] : []),
                ...audioLayerList.map((l) => ({
                    cls: 'is-audio',
                    label: l.lane || (l.stem === 'music' ? 'Music' : l.stem === 'voice' ? 'Voice' : 'Audio'),
                    audioId: l.id,
                    muted: Boolean(l.muted),
                    solo: soloAudioId === l.id,
                })),
            ];
            trackLabels.innerHTML = labelItems.map((it) => {
                if (!it.audioId) return `<div class="shot-tl-lbl ${it.cls}" title="${esc(it.label)}">${esc(it.label)}</div>`;
                return `<div class="shot-tl-lbl ${it.cls}" title="${esc(it.label)}">
                    <span class="shot-tl-lbl-text">${esc(it.label)}</span>
                    <span class="shot-tl-lbl-btns">
                        <button type="button" class="shot-tl-lbl-btn${it.muted ? ' is-on' : ''}" data-lbl-mute="${esc(it.audioId)}" aria-pressed="${it.muted}" title="Mute track">M</button>
                        <button type="button" class="shot-tl-lbl-btn${it.solo ? ' is-solo' : ''}" data-lbl-solo="${esc(it.audioId)}" aria-pressed="${it.solo}" title="Solo track">S</button>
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
            clipVideo.hidden = true;
            paint();
        });
    }

    const seekHyperframeIframe = (iframe, localT) => {
        try {
            const win = iframe.contentWindow;
            if (!win) return;
            const timelines = win.__timelines;
            if (timelines && typeof timelines === 'object') {
                const tlObj = timelines.main || Object.values(timelines)[0];
                if (tlObj && typeof tlObj.seek === 'function') {
                    tlObj.pause?.();
                    tlObj.seek(localT);
                }
            }
            win.postMessage({ type: 'hf-seek', time: localT }, '*');
        } catch {}
    };

    let stageDrag = null;
    const commitLayers = () => {
        attachGenAudio();
        refreshScaleAndRender();
        onLayersChange?.(layers);
    };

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
        layers = cloneVal(snap.layers);
        markers = normalizeTimelineMarkers(cloneVal(snap.markers));
        attachGenAudio();
        refreshScaleAndRender();
        syncGenAudio();
        if (clipEdits.length) onUpdateClips?.(clipEdits);
        onLayersChange?.(layers);
        onMarkersChange?.(markers);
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

    const openEditorForLayer = (layer, opener = el) => {
        openLayerEditor({
            opener,
            layer,
            totalDuration: total,
            playheadTime: time,
            projectMedia: mediaState,
            onUploadMedia,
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
        clips: clips.map((c, idx) => ({
            caption: c.caption || `Shot ${idx + 1}`,
            duration: round2(c.duration),
            media_path: c.media_path || '',
            source_start: Number(c.source_start) || 0,
            muted: Boolean(c.muted),
            volume: c.volume != null ? Number(c.volume) : 1,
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

    const syncCaptions = () => {
        if (!vttCaptionEl) return;
        const captionLayers = layers.filter(isCaptionLayer);
        let activeCue = '';
        let pos = 'bottom';
        for (const layer of captionLayers) {
            const { start, end } = layerSpan(layer, total);
            if (time < start - 1e-6 || time >= end - 1e-6) continue;
            const cues = ensureVttLoaded(layer);
            const localT = time - start;
            const hit = cues.find((c) => localT >= c.start && localT <= c.end);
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

    const syncStageOverlays = () => {
        if (!stageOverlays) return;
        const active = layers.filter((layer) => {
            if (!isVisualLayer(layer)) return false;
            const { start, end } = layerSpan(layer, 2);
            return time >= start - 1e-6 && time < end - 1e-6;
        });
        const activeIds = new Set(active.map((l) => String(l.id)));
        for (const node of [...stageOverlays.children]) {
            if (node.dataset.stageLayerId && !activeIds.has(node.dataset.stageLayerId)) node.remove();
        }
        for (const layer of active) {
            const idStr = String(layer.id);
            const { start, duration } = layerSpan(layer, 2);
            const localT = Math.max(0, time - start);
            const progress = Math.max(0, Math.min(1, localT / Math.max(0.05, duration)));
            let node = stageOverlays.querySelector(`[data-stage-layer-id="${CSS.escape(idStr)}"]`);
            const renderSig = JSON.stringify([
                layer.kind, layer.text, layer.svg, layer.html, layer.media_path, layer.url,
                layer.composition_slug || layer.slug, layer.font_size, layer.color, layer.bg_style, layer.animation,
            ]);
            if (!node) {
                node = document.createElement('div');
                node.className = `shot-tl-stage-overlay is-kind-${layer.kind || 'text'}`;
                node.dataset.stageLayerId = idStr;
                node.addEventListener('dblclick', (ev) => {
                    ev.stopPropagation();
                    const cur = layers.find((x) => String(x.id) === idStr);
                    if (cur) openEditorForLayer(cur, node);
                });
                node.addEventListener('pointerdown', (ev) => {
                    if (ev.button !== 0) return;
                    ev.stopPropagation();
                    const cur = layers.find((x) => String(x.id) === idStr);
                    if (!cur) return;
                    selectedLayerId = cur.id;
                    renderTracks();
                    syncStageOverlays();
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
                        origW: Number(cur.width_pct ?? cur.w ?? (cur.kind === 'hyperframe' ? 92 : cur.kind === 'text' ? 84 : 38)),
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
                    let nx = Math.max(5, Math.min(95, stageDrag.origX + dxPct));
                    let ny = Math.max(5, Math.min(95, stageDrag.origY + dyPct));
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
                    const bg = layer.bg_style === 'transparent' ? 'transparent' : layer.bg_style === 'card' ? 'rgba(249,115,22,.92)' : 'rgba(15,23,42,.82)';
                    inner.innerHTML = `<div class="shot-tl-stage-text" style="font-size:${Number(layer.font_size) || 28}px;color:${esc(layer.color || '#ffffff')};background:${bg}">${esc(layer.text || '')}</div>`;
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
                    iframe.setAttribute('sandbox', 'allow-scripts allow-same-origin');
                    iframe.addEventListener('load', () => {
                        try {
                            const scheme = getComputedStyle(document.documentElement).colorScheme || 'dark';
                            iframe.style.colorScheme = scheme;
                            const docEl = iframe.contentDocument?.documentElement;
                            if (docEl) docEl.style.colorScheme = scheme;
                        } catch {}
                        const cur = layers.find((x) => String(x.id) === idStr);
                        if (!cur) return;
                        const { start: cs } = layerSpan(cur, 2);
                        seekHyperframeIframe(iframe, Math.max(0, (Number(cur.in_offset) || 0) + (time - cs)));
                    });
                    inner.replaceChildren(iframe);
                }
                const handles = ['nw', 'ne', 'sw', 'se'].map((dir) => {
                    const h = document.createElement('span');
                    h.className = `shot-tl-stage-resize is-${dir}`;
                    h.dataset.stageResize = dir;
                    h.title = 'Drag to resize overlay';
                    return h;
                });
                node.replaceChildren(inner, ...handles);
            }
            node.classList.toggle('is-selected', layer.id === selectedLayerId);
            const boxAnchor = layer.width_pct == null && (layer.w != null || layer.h != null);
            const x = layer.x != null ? Number(layer.x) : (boxAnchor ? 4 : 50);
            const y = layer.y != null ? Number(layer.y) : (boxAnchor ? 6 : (layer.kind === 'text' ? 14 : 50));
            const wPct = layer.width_pct != null ? Number(layer.width_pct) : (layer.w != null ? Number(layer.w) : (layer.kind === 'hyperframe' ? 92 : layer.kind === 'text' ? 84 : 38));
            const baseOp = layer.opacity != null ? Number(layer.opacity) : 1;
            let envOp = 1;
            let animShiftY = 0;
            let animScale = 1;
            if ((layer.animation || 'fade') !== 'none') {
                const fadeS = Math.min(0.35, duration * 0.25);
                const fadeInK = fadeS > 0 ? Math.min(1, localT / fadeS) : 1;
                const fadeOutK = fadeS > 0 ? Math.min(1, (duration - localT) / fadeS) : 1;
                envOp = Math.max(0, Math.min(fadeInK, fadeOutK));
                if (layer.animation === 'slide-up') animShiftY = (1 - fadeInK) * 14;
                if (layer.animation === 'pop') animScale = 0.92 + 0.08 * fadeInK;
            }
            node.style.left = `${x}%`;
            node.style.top = `${y}%`;
            node.style.width = `${wPct}%`;
            if (boxAnchor && layer.h != null) node.style.height = `${Number(layer.h)}%`;
            else node.style.height = '';
            node.style.opacity = String(Math.max(0, Math.min(1, baseOp * envOp)));
            node.style.transform = boxAnchor
                ? `translate(0, ${animShiftY.toFixed(1)}px) scale(${animScale.toFixed(3)})`
                : `translate(-50%, calc(-50% + ${animShiftY.toFixed(1)}px)) scale(${animScale.toFixed(3)})`;
            node.style.setProperty('--tl-progress', progress.toFixed(4));
            if (layer.kind === 'hyperframe') {
                const iframe = node.querySelector('iframe.shot-tl-hf-frame');
                if (iframe) seekHyperframeIframe(iframe, Math.max(0, (Number(layer.in_offset) || 0) + localT));
            }
        }
    };

    const syncClipVideo = (clip) => {
        if (!clipVideo) return false;
        const url = clip?.media_path ? mediaSrcFor(clip.media_path) : '';
        if (!url) {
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
        clipVideo.muted = Boolean(muted || clip.muted);
        try { clipVideo.volume = Math.max(0, Math.min(1, Number(clip.volume ?? 1))); } catch {}
        const targetTime = Math.max(0, (Number(clip.source_start) || 0) + (time - clip.start));
        try {
            const clamped = clipVideo.duration ? Math.min(Math.max(0, clipVideo.duration - 0.04), targetTime) : targetTime;
            const drift = Math.abs((clipVideo.currentTime || 0) - clamped);
            if (!playing) {
                if (!clipVideo.paused) clipVideo.pause();
                if (drift > 0.04) clipVideo.currentTime = clamped;
            } else {
                if (drift > 0.22) clipVideo.currentTime = clamped;
                if (clipVideo.paused) clipVideo.play().catch(() => {});
            }
        } catch { /* metadata not ready */ }
        return true;
    };

    let shownIndex = -2;
    const paint = () => {
        playhead.style.left = pct(time);
        playhead.setAttribute('aria-valuenow', String(Math.round(time * FPS)));
        playhead.setAttribute('aria-valuetext', frameTimecode(time));
        $('[data-tl-time]').textContent = `${frameTimecode(time)} / ${frameTimecode(total)}`;
        const i = clipIndexAt(clips, time);
        const inside = i >= 0 && time >= clips[i].start - 1e-6 && time < clips[i].end - 1e-6;
        const idx = inside || (i === clips.length - 1 && time >= total - 1e-6) ? i : -1;
        const clip = clips[idx];
        const stills = images[idx] || [];
        const progress = clip ? (time - clip.start) / clip.duration : 0;
        const frame = shotFrameAt(stills, progress, clip?.end_hold, clip?.duration);
        const first = frame.first?.src || '';
        const next = frame.next?.src || '';
        const showPreviz = previewMode === 'previz' && Boolean(previzVideo?.getAttribute('src'));
        if (showPreviz) {
            frameImg.hidden = true;
            nextImage.hidden = true;
            noImage.hidden = true;
            if (clipVideo) { try { clipVideo.pause(); } catch {} clipVideo.hidden = true; }
            if (stageOverlays) stageOverlays.hidden = true;
            if (vttCaptionEl) vttCaptionEl.hidden = true;
            previzVideo.hidden = false;
            try {
                const targetTime = Math.min(previzVideo.duration || time, time);
                const drift = Math.abs((previzVideo.currentTime || 0) - targetTime);
                if (playing ? drift > 0.14 : drift > 0.04) previzVideo.currentTime = targetTime;
            } catch { /* metadata not ready yet */ }
        } else {
            if (previzVideo) previzVideo.hidden = true;
            if (stageOverlays) stageOverlays.hidden = false;
            const usingClipVideo = syncClipVideo(clip);
            if (usingClipVideo) {
                frameImg.hidden = true;
                nextImage.hidden = true;
                noImage.hidden = true;
            } else {
                if (first && frameImg.getAttribute('src') !== first) frameImg.src = first;
                if (next && nextImage.getAttribute('src') !== next) nextImage.src = next;
                frameImg.hidden = !first;
                nextImage.hidden = !next || frame.opacity === 0;
                nextImage.style.opacity = frame.opacity;
                noImage.hidden = idx < 0 || Boolean(first);
            }
            syncStageOverlays();
            syncCaptions();
        }
        if (scenesLayer && !scenesLayer.hidden) {
            const spans = computeSceneSpans(scenesList, clips);
            const active = spans.find((s) => time >= s.start - 1e-6 && time < s.end - 1e-6);
            scenesLayer.querySelectorAll('[data-tl-scene-id]').forEach((btn) => {
                btn.classList.toggle('is-active', Boolean(active && btn.dataset.tlSceneId === active.id));
            });
        }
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
        time = Math.max(0, Math.min(Math.max(total, targetSec || 0, layerEnd()), position));
        syncAudioTime();
        syncGenAudio();
        paint();
    };

    const stop = () => {
        playing = false;
        sceneStopAt = null;
        cancelAnimationFrame(raf);
        raf = 0;
        if (audioEl) { try { audioEl.pause(); } catch {} }
        if (previzVideo) { try { previzVideo.pause(); } catch {} }
        if (clipVideo) { try { clipVideo.pause(); } catch {} }
        syncGenAudio();
        const b = $('[data-tl-play]');
        b.classList.remove('is-playing');
        b.setAttribute('aria-label', 'Play');
        b.title = 'Play (Space)';
    };

    const tick = (now) => {
        const playEnd = Math.max(total, audioDur || 0, layerEnd());
        const ceiling = sceneStopAt != null ? Math.min(playEnd, sceneStopAt) : playEnd;
        time = Math.min(ceiling, playFrom + (now - playAt) / 1000);
        syncGenAudio();
        paint();
        keepPlayheadVisible();
        if (time >= ceiling) { stop(); return; }
        raf = requestAnimationFrame(tick);
    };

    const play = () => {
        if (!clips.length) return;
        const playEnd = Math.max(total, audioDur || 0, layerEnd());
        if (time >= playEnd - 1e-6) time = 0;
        playing = true;
        playFrom = time;
        playAt = performance.now();
        if (audioEl) {
            syncAudioTime();
            audioEl.play().catch(() => {});
        }
        if (previewMode === 'previz' && previzVideo?.getAttribute('src')) {
            syncPrevizMute();
            try { previzVideo.currentTime = Math.min(previzVideo.duration || time, time); } catch {}
            previzVideo.play().catch(() => {});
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
                if (clips[j].board !== c.board) continue;
                clips[j].start = round2(Math.max(c.boardOffset || 0, clips[j].start + delta));
                clips[j].end = round2(clips[j].start + clips[j].duration);
                changed.push(j);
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
    // Return pointer focus to the editor without stealing Tab focus from keyboard users.
    el.addEventListener('click', (e) => {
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
                ly.muted = !ly.muted;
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

    track.addEventListener('dblclick', (e) => {
        if (e.target.closest('[data-tl-trim], [data-tl-layer-trim]')) return;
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
    track.addEventListener('pointerdown', (e) => {
        if (e.button !== 0 || e.target.closest('button')) return;
        const layerTrim = e.target.closest('[data-tl-layer-trim]');
        if (layerTrim) {
            const lid = layerTrim.dataset.tlLayerTrimId;
            const layer = layers.find((l) => String(l.id) === String(lid));
            if (layer) {
                e.preventDefault();
                e.stopPropagation();
                if (playing) stop();
                selectedLayerId = layer.id;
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
                    origSourceStart: Number(layer.source_start) || 0,
                    moved: false,
                    snap,
                };
                track.setPointerCapture?.(e.pointerId);
                renderTracks();
                return;
            }
        }
        const layerMove = e.target.closest('[data-tl-layer-move]');
        if (layerMove) {
            const lid = layerMove.dataset.tlLayerMove;
            const layer = layers.find((l) => String(l.id) === String(lid));
            if (layer) {
                e.preventDefault();
                e.stopPropagation();
                if (playing) stop();
                selectedLayerId = layer.id;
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
                track.setPointerCapture?.(e.pointerId);
                renderTracks();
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
        (clipEl || track).setPointerCapture?.(e.pointerId);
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
                        const hitStart = findClosestTimelineSnap(candStart, buildSnapPoints(), snapThresh);
                        const hitEnd = findClosestTimelineSnap(candStart + dragEdit.origDuration, buildSnapPoints(), snapThresh);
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
                        const hit = findClosestTimelineSnap(rawT, buildSnapPoints(), snapThresh);
                        if (hit) { snappedT = hit.time; guide = hit.time; }
                    }
                    const nextStart = round2(Math.max(0, Math.min(dragEdit.origEnd - MIN_CLIP_SECONDS, snappedT)));
                    const delta = round2(nextStart - dragEdit.origStart);
                    layer.start = nextStart;
                    layer.duration = round2(Math.max(MIN_CLIP_SECONDS, dragEdit.origEnd - nextStart));
                    if (isAudioLayer(layer) && dragEdit.origSourceStart >= 0) {
                        layer.source_start = round2(Math.max(0, dragEdit.origSourceStart + delta));
                    }
                    if (Math.abs(delta) >= 0.005) dragEdit.moved = true;
                } else {
                    let snappedT = snapFrame(rawT);
                    if (snapEnabled && !e.altKey) {
                        const hit = findClosestTimelineSnap(rawT, buildSnapPoints(), snapThresh);
                        if (hit) { snappedT = hit.time; guide = hit.time; }
                    }
                    const nextEnd = round2(Math.max(dragEdit.origStart + MIN_CLIP_SECONDS, snappedT));
                    layer.duration = round2(nextEnd - dragEdit.origStart);
                    if (Math.abs(layer.duration - dragEdit.origDuration) >= 0.005) dragEdit.moved = true;
                }
                showSnapGuide(guide);
                refreshScaleAndRender();
                syncGenAudio();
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
            clips.forEach((c, i) => { c.start = dragEdit.origClips[i].start; c.end = dragEdit.origClips[i].end; c.duration = dragEdit.origClips[i].duration; });
            if (dragEdit.mode === 'trim-l') {
                const nextStart = Math.max(clips[idx].boardOffset || 0, Math.min(orig.end - MIN_CLIP_SECONDS, snappedT));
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
                dragEdit = null;
                if (moved) {
                    if (preSnap) { undoStack.push(preSnap); if (undoStack.length > 50) undoStack.shift(); redoStack.length = 0; }
                    onLayersChange?.(layers);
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
            if (e.key === ' ') togglePlayback();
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
        else if (e.key === 'End') { e.preventDefault(); if (playing) stop(); seek(total); keepPlayheadVisible(); }
        else if (e.key === 'm' || e.key === 'M') { e.preventDefault(); addMarkerAtTime(time); }
        else if (e.key === 's' || e.key === 'S') { e.preventDefault(); splitAtPlayhead(); }
    };
    document.addEventListener('keydown', timelineKeys, { signal: ac.signal });

    const resize = typeof ResizeObserver === 'function' ? new ResizeObserver(() => drawRuler()) : null;
    resize?.observe(scroll);

    renderTracks();
    applyZoom(zoom, 0);
    paint();

    return {
        el, clips, total,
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
                if (previewModeDock) previewModeDock.hidden = true;
                if (previzVideo) {
                    try { previzVideo.pause(); } catch {}
                    previzVideo.removeAttribute('src');
                    previzVideo.hidden = true;
                }
                setPreviewMode('stills');
                return;
            }
            previzInfo = { ...info };
            if (previzVideo.getAttribute('src') !== info.url) {
                previzVideo.src = info.url;
            }
            if (previewModeDock) previewModeDock.hidden = false;
            syncPrevizMute();
            if (switchToPreviz || previewMode === 'previz') {
                setPreviewMode('previz');
            }
        },
        setProjectMedia(nextMedia) {
            mediaState = {
                items: Array.isArray(nextMedia?.items) ? nextMedia.items : [],
                hyperframes: Array.isArray(nextMedia?.hyperframes) ? nextMedia.hyperframes : [],
            };
        },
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
            if (audioEl) { audioEl.src = ''; audioEl = null; }
            if (clipVideo) { try { clipVideo.pause(); } catch {} clipVideo.removeAttribute('src'); }
            if (previzVideo) { try { previzVideo.pause(); } catch {} previzVideo.removeAttribute('src'); }
            genAudio.forEach((entry) => { try { entry.el.pause(); entry.el.src = ''; } catch {} });
            genAudio.clear();
            vttCache.clear();
            waveformCache.clear();
            el.remove();
        },
    };
}
