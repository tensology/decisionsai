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

const FPS = TIMELINE_FRAME_RATE;
const MIN_CLIP_SECONDS = 0.2;
const ZOOM_STEP = 1.25;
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

export function createShotTimeline(host, {
    shots = [],
    targetDuration = null,
    markers: initialMarkers = [],
    layers: initialLayers = [],
    audio = null,
    onUpdateClips = null,
    onSplitClip = null,
    onReorderClips = null,
    onMarkersChange = null,
    onLayersChange = null,
    onUploadAudio = null,
    onTargetDurationChange = null,
    onExportMp4 = null,
    onOpenShot = null,
    onSelectClip = null,
    onSelectAudioClip = null,
    resolveAudioUrl = null,
    initialIndex = null,
} = {}) {
    let { clips, duration: contentEnd } = layoutShots(shots);
    let targetSec = Number.isFinite(Number(targetDuration)) && Number(targetDuration) > 0 ? round2(targetDuration) : null;
    let markers = normalizeTimelineMarkers(initialMarkers);
    let layers = Array.isArray(initialLayers) ? initialLayers.map((l) => ({ ...l })) : [];
    let currentAudio = audio && audio.url ? { ...audio } : null;
    let audioDur = Number.isFinite(Number(currentAudio?.duration)) && Number(currentAudio.duration) > 0 ? Number(currentAudio.duration) : 0;
    // Generative audio clips are timeline layers with kind 'audio' ({ id, name, url | asset_id, start, duration, node }).
    // Each sits on its own lane under the soundtrack, on the same timebase as the shots.
    const isAudioLayer = (l) => l?.kind === 'audio';
    const textLayers = () => layers.filter((l) => !isAudioLayer(l));
    const genAudio = new Map();
    let selectedAudioId = null;
    const audioSpan = (layer) => {
        const start = Math.max(0, Number(layer.start) || 0);
        const duration = Math.max(MIN_CLIP_SECONDS, Number(layer.duration) || genAudio.get(layer.id)?.duration || MIN_CLIP_SECONDS);
        return { start, end: start + duration, duration };
    };
    const genAudioEnd = () => layers.filter(isAudioLayer).reduce((end, l) => Math.max(end, audioSpan(l).end), 0);

    const effectiveEnd = () => Math.max(contentEnd, targetSec || 0, audioDur || 0, genAudioEnd(), 1 / FPS);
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

    const attachGenAudio = () => {
        for (const layer of layers.filter(isAudioLayer)) {
            const url = String((resolveAudioUrl ? resolveAudioUrl(layer) : layer.url) || '');
            if (!url || genAudio.has(layer.id)) continue;
            const element = new Audio(url);
            element.preload = 'auto';
            element.muted = muted;
            const entry = { el: element, duration: 0 };
            element.addEventListener('loadedmetadata', () => {
                if (genAudio.get(layer.id) !== entry || !Number.isFinite(element.duration) || element.duration <= 0) return;
                entry.duration = round2(element.duration);
                if (!(Number(layer.duration) > 0)) refreshScaleAndRender();
            });
            genAudio.set(layer.id, entry);
        }
    };
    attachGenAudio();
    // Playhead -> generative audio: inside a clip it plays from (playhead - clip start); outside it, or when paused, it is silent.
    const syncGenAudio = () => {
        for (const layer of layers.filter(isAudioLayer)) {
            const entry = genAudio.get(layer.id);
            if (!entry) continue;
            const a = entry.el;
            const { start, end } = audioSpan(layer);
            if (time < start - 1e-6 || time >= end - 1e-6) { if (!a.paused) a.pause(); continue; }
            const offset = time - start;
            try {
                if (!playing) {
                    if (!a.paused) a.pause();
                    if (Math.abs((a.currentTime || 0) - offset) > 0.001) a.currentTime = offset;
                } else if (a.paused) {
                    a.currentTime = offset;
                    a.play().catch(() => {});
                } else if (Math.abs((a.currentTime || 0) - offset) > 0.08) {
                    a.currentTime = offset;
                }
            } catch { /* metadata not ready yet */ }
        }
    };

    const el = document.createElement('div');
    el.className = 'shot-tl';
    el.tabIndex = 0;
    el.setAttribute('role', 'group');
    el.setAttribute('aria-label', 'Storyboard timeline editor');
    el.innerHTML = `
        <div class="shot-tl-preview">
            <img data-tl-frame alt="" hidden>
            <img data-tl-next-image alt="" aria-hidden="true" hidden>
            <p class="shot-tl-noimage" data-tl-noimage hidden>No image for this shot yet</p>
            <p class="shot-tl-overlay" data-tl-overlay hidden></p>
            <p class="shot-tl-caption" data-tl-caption></p>
        </div>
        <div class="shot-tl-bar">
            <div class="shot-tl-transport">
                <button type="button" class="header-button" data-tl-prev aria-label="Previous frame" title="Previous frame (Left arrow)">&#9664;&#8203;|</button>
                <button type="button" class="header-button" data-tl-play aria-label="Play" title="Play (Space)">&#9654;</button>
                <button type="button" class="header-button" data-tl-next aria-label="Next frame" title="Next frame (Right arrow)">|&#8203;&#9654;</button>
                <span class="shot-tl-time" data-tl-time aria-live="off"></span>
                <label class="shot-tl-target" title="Target storyboard duration in seconds">
                    <span>Target</span>
                    <input type="number" step="0.01" min="0" placeholder="auto" data-tl-target value="${targetSec != null ? esc(targetSec) : ''}" aria-label="Target duration in seconds">
                    <span>s</span>
                </label>
            </div>
            <div class="shot-tl-tools">
                <button type="button" class="header-button" data-tl-split title="Split shot at playhead (S)" ${onSplitClip ? '' : 'hidden'}>Split</button>
                <button type="button" class="header-button" data-tl-marker title="Add beat marker at playhead (M)">+ Marker</button>
                <div class="shot-tl-layer-wrap">
                    <button type="button" class="header-button" data-tl-add-layer aria-haspopup="menu" aria-expanded="false" title="Add timeline layer">+ Layer</button>
                    <div class="shot-tl-layer-menu hidden" data-tl-layer-menu role="menu">
                        <button type="button" role="menuitem" data-tl-add-text-layer>Text overlay layer</button>
                        <button type="button" role="menuitem" data-tl-add-audio-layer>Audio track (upload MP3/WAV)</button>
                    </div>
                </div>
                <input type="file" accept="audio/*,.mp3,.wav,.m4a,.ogg" data-tl-audio-file hidden>
                <button type="button" class="header-button" data-tl-snap aria-pressed="true" title="Snap edges to playhead, clips, and markers">Snap</button>
                <button type="button" class="header-button" data-tl-ripple aria-pressed="true" title="Shift downstream shots when trimming">Ripple</button>
                <button type="button" class="header-button" data-tl-mute aria-pressed="false" title="Mute / unmute audio track"${currentAudio ? '' : ' hidden'}>Audio</button>
                ${onExportMp4 ? '<button type="button" class="header-button primary" data-tl-export title="Render storyboard to MP4 using local FFmpeg">Export MP4</button>' : ''}
                <span class="shot-tl-zoom"><button type="button" class="header-button" data-tl-zoom-out aria-label="Zoom out">&minus;</button><span data-tl-zoom></span><button type="button" class="header-button" data-tl-zoom-in aria-label="Zoom in">+</button></span>
            </div>
        </div>
        <div class="shot-tl-inspector" data-tl-inspector>
            <strong class="shot-tl-insp-title" data-tl-insp-title></strong>
            <label><span>Start</span><input type="number" step="0.05" min="0" data-tl-insp-start aria-label="Selected shot start seconds"><span>s</span></label>
            <label><span>End</span><input type="number" step="0.05" min="0.2" data-tl-insp-end aria-label="Selected shot end seconds"><span>s</span></label>
            <label><span>Dur</span><input type="number" step="0.05" min="0.2" data-tl-insp-dur aria-label="Selected shot duration seconds"><span>s</span></label>
            <div class="shot-tl-insp-order">
                <button type="button" class="header-button" data-tl-move-left title="Move shot earlier">&#8592;</button>
                <button type="button" class="header-button" data-tl-move-right title="Move shot later">&#8594;</button>
            </div>
            <span class="shot-tl-shot" data-tl-shot></span>
            ${onOpenShot ? '<button type="button" class="header-button" data-tl-edit-shot aria-haspopup="dialog">Edit shot</button>' : ''}
        </div>
        ${clips.some((clip) => clip.note) ? `
            <section class="shot-tl-notes" aria-label="Shot notes">
                <div class="shot-tl-notes-heading">
                    <span>Shot notes</span>
                    <strong data-tl-note-title></strong>
                </div>
                <div class="shot-tl-notes-body" data-tl-note tabindex="0" aria-label="Current shot notes"></div>
            </section>` : ''}
        <div class="shot-tl-scroll" data-tl-scroll>
            <div class="shot-tl-track" data-tl-track>
                <div class="shot-tl-ruler" data-tl-ruler></div>
                <div class="shot-tl-markers" data-tl-markers aria-label="Beat markers"></div>
                <div class="shot-tl-row shot-tl-frames" data-tl-frames aria-label="Shots"></div>
                <div class="shot-tl-row shot-tl-captions" data-tl-captions aria-label="Captions"></div>
                <div class="shot-tl-extra-layers" data-tl-extra-layers></div>
                <div class="shot-tl-row shot-tl-audio" data-tl-audio aria-label="Audio track"></div>
                <div class="shot-tl-gen-audio" data-tl-gen-audio aria-label="Generative audio"></div>
                <div class="shot-tl-target-line" data-tl-target-line hidden></div>
                <div class="shot-tl-snap-guide" data-tl-snap-guide hidden></div>
                <div class="shot-tl-playhead" data-tl-playhead role="slider" aria-label="Playhead" aria-valuemin="0"></div>
            </div>
        </div>`;
    host.replaceChildren(el);

    const $ = (s) => el.querySelector(s);
    const scroll = $('[data-tl-scroll]'), track = $('[data-tl-track]'), ruler = $('[data-tl-ruler]');
    const markersLayer = $('[data-tl-markers]'), framesRow = $('[data-tl-frames]'), captionsRow = $('[data-tl-captions]');
    const playhead = $('[data-tl-playhead]'), snapGuide = $('[data-tl-snap-guide]'), targetLine = $('[data-tl-target-line]');
    const frameImg = $('[data-tl-frame]'), noImage = $('[data-tl-noimage]'), captionEl = $('[data-tl-caption]');
    const nextImage = $('[data-tl-next-image]');
    const noteTitle = $('[data-tl-note-title]'), noteBody = $('[data-tl-note]');
    const inspTitle = $('[data-tl-insp-title]'), inspStart = $('[data-tl-insp-start]'), inspEnd = $('[data-tl-insp-end]'), inspDur = $('[data-tl-insp-dur]');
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
        framesRow.innerHTML = clips.map((c, i) => {
            const stills = images[i];
            const cls = ['shot-tl-clip', stills.length ? 'has-image' : '', i === selectedIndex ? 'is-selected' : '', i === shownIndex ? 'is-current' : ''].filter(Boolean).join(' ');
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
            extraLayersEl.innerHTML = textLayers().map((layer) => {
                const start = Math.max(0, Number(layer.start) || 0);
                const dur = Math.max(0.5, Number(layer.duration) || Math.min(2, total));
                return `<div class="shot-tl-row shot-tl-overlay-row" data-tl-layer-id="${esc(layer.id)}">
                    <div class="shot-tl-overlay-clip" style="left:${pct(start)};width:${pct(dur)}" title="Double-click to edit overlay text, right-click to remove">
                        <span>${esc(layer.text || layer.name || 'Text overlay')}</span>
                    </div>
                </div>`;
            }).join('');
        }
        const audioRow = $('[data-tl-audio]');
        if (audioRow) {
            if (currentAudio?.url) {
                const aLen = audioDur || targetSec || contentEnd || 1;
                audioRow.innerHTML = `<div class="shot-tl-audio-clip" style="left:0%;width:${pct(aLen)}"><span>&#9835; ${esc(currentAudio.name || 'Audio track')}${audioDur ? ` (${audioDur.toFixed(2)}s)` : ''}</span></div>`;
            } else {
                audioRow.innerHTML = `<button type="button" class="shot-tl-audio-empty" data-tl-attach-audio>+ Attach audio track (MP3 / WAV)</button>`;
            }
        }
        const genAudioRows = $('[data-tl-gen-audio]');
        if (genAudioRows) {
            genAudioRows.innerHTML = layers.filter(isAudioLayer).map((layer) => {
                const { start, end, duration } = audioSpan(layer);
                const title = layer.name || 'Generative audio';
                return `<div class="shot-tl-row shot-tl-audio" data-tl-gen-audio-row="${esc(layer.id)}">
                    <div class="shot-tl-audio-clip shot-tl-gen-audio-clip${layer.id === selectedAudioId ? ' is-selected' : ''}" data-tl-gen-audio-id="${esc(layer.id)}" style="left:${pct(start)};width:${pct(duration)}" title="${esc(`${title}: ${frameTimecode(start)} to ${frameTimecode(end)}`)}">
                        <span>&#9835; ${esc(title)} · ${start.toFixed(2)}–${end.toFixed(2)}s (${duration.toFixed(2)}s)</span>
                    </div>
                </div>`;
            }).join('');
        }
        const muteBtn = $('[data-tl-mute]');
        if (muteBtn) muteBtn.hidden = !currentAudio?.url && !genAudio.size;
        markersLayer.innerHTML = markers.map((m) => `<button type="button" class="shot-tl-marker" data-tl-marker-id="${esc(m.id)}" style="left:${pct(m.time)}" title="${esc(m.title || 'Beat marker')} (${formatTimelineSnapTime(m.time)}) — Right-click to delete"><span></span></button>`).join('');
        if (targetSec != null) {
            targetLine.style.left = pct(targetSec);
            targetLine.title = `Target duration: ${targetSec}s`;
            targetLine.hidden = false;
        } else {
            targetLine.hidden = true;
        }
        playhead.setAttribute('aria-valuemax', String(Math.round(total * FPS)));
        syncInspector();
    };

    const syncInspector = () => {
        const c = clips[selectedIndex];
        const insp = $('[data-tl-inspector]');
        if (!c || !insp) return;
        const localStart = round2(c.start - (c.boardOffset || 0));
        const localEnd = round2(c.end - (c.boardOffset || 0));
        inspTitle.textContent = c.caption || `Shot ${selectedIndex + 1}`;
        inspStart.value = String(localStart);
        inspEnd.value = String(localEnd);
        inspDur.value = String(round2(c.duration));
        const sameBoardPrev = selectedIndex > 0 && clips[selectedIndex - 1]?.board === c.board;
        const sameBoardNext = selectedIndex < clips.length - 1 && clips[selectedIndex + 1]?.board === c.board;
        const moveL = $('[data-tl-move-left]'), moveR = $('[data-tl-move-right]');
        if (moveL) moveL.disabled = !sameBoardPrev || !onReorderClips;
        if (moveR) moveR.disabled = !sameBoardNext || !onReorderClips;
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
        const visibleStart = (scroll.scrollLeft / w) * projectDuration;
        const visibleEnd = ((scroll.scrollLeft + scroll.clientWidth) / w) * projectDuration;
        ruler.innerHTML = getTimelineRulerTicks(projectDuration, zoom, visibleStart, visibleEnd)
            .map((t) => `<span class="shot-tl-tick${t.isMajor ? ' is-major' : ''}" style="left:${t.left}%">${esc(t.label)}</span>`).join('');
    };

    const applyZoom = (next, anchorTime = time) => {
        const anchorX = (anchorTime / projectDuration) * track.clientWidth - scroll.scrollLeft;
        zoom = Math.max(minZoom, clampTimelineZoom(next));
        track.style.width = `${getTimelineTrackWidthPercent(projectDuration, zoom)}%`;
        scroll.scrollLeft = Math.max(0, (anchorTime / projectDuration) * track.clientWidth - anchorX);
        $('[data-tl-zoom]').textContent = getTimelineZoomLabel(zoom);
        $('[data-tl-zoom-out]').disabled = zoom <= minZoom + 1e-6;
        $('[data-tl-zoom-in]').disabled = zoom >= TIMELINE_MAX_ZOOM - 1e-6;
        drawRuler();
    };

    const keepPlayheadVisible = () => {
        const x = (time / projectDuration) * track.clientWidth;
        if (x < scroll.scrollLeft || x > scroll.scrollLeft + scroll.clientWidth - 24) scroll.scrollLeft = Math.max(0, x - scroll.clientWidth * 0.25);
    };

    let shownIndex = -2;
    const paint = () => {
        playhead.style.left = pct(time);
        playhead.setAttribute('aria-valuenow', String(Math.round(time * FPS)));
        playhead.setAttribute('aria-valuetext', frameTimecode(time));
        const suffix = targetSec != null ? ` (target ${targetSec.toFixed(2)}s)` : '';
        $('[data-tl-time]').textContent = `${frameTimecode(time)} / ${frameTimecode(total)}${suffix}`;
        const i = clipIndexAt(clips, time);
        const inside = i >= 0 && time >= clips[i].start - 1e-6 && time < clips[i].end - 1e-6;
        const idx = inside || (i === clips.length - 1 && time >= total - 1e-6) ? i : -1;
        $('[data-tl-shot]').textContent = idx >= 0 ? `Shot ${idx + 1} of ${clips.length}` : (clips.length ? 'Gap' : 'No shots');
        const overlayEl = $('[data-tl-overlay]');
        if (overlayEl) {
            const activeOverlay = textLayers().find((l) => {
                const s = Math.max(0, Number(l.start) || 0);
                const d = Math.max(0.5, Number(l.duration) || 2);
                return time >= s - 1e-6 && time < s + d - 1e-6;
            });
            overlayEl.textContent = activeOverlay?.text || '';
            overlayEl.hidden = !activeOverlay?.text;
        }
        const clip = clips[idx];
        const stills = images[idx] || [];
        const progress = clip ? (time - clip.start) / clip.duration : 0;
        const frame = shotFrameAt(stills, progress, clip?.end_hold, clip?.duration);
        const first = frame.first?.src || '';
        const next = frame.next?.src || '';
        if (first && frameImg.getAttribute('src') !== first) frameImg.src = first;
        if (next && nextImage.getAttribute('src') !== next) nextImage.src = next;
        frameImg.hidden = !first;
        nextImage.hidden = !next || frame.opacity === 0;
        nextImage.style.opacity = frame.opacity;
        noImage.hidden = idx < 0 || Boolean(first);
        if (idx !== shownIndex) {
            shownIndex = idx;
            if (idx >= 0 && idx !== selectedIndex && !dragEdit) selectClip(idx, { auto: true });
            el.querySelectorAll('.shot-tl-clip.is-current, .shot-tl-cap.is-current').forEach((n) => n.classList.remove('is-current'));
            if (idx >= 0) el.querySelectorAll(`[data-tl-clip="${idx}"], [data-tl-cap="${idx}"]`).forEach((n) => n.classList.add('is-current'));
            frameImg.alt = idx >= 0 ? (clips[idx].caption || `Shot ${idx + 1}`) : '';
            captionEl.textContent = idx >= 0 ? (clips[idx].caption || '') : '';
            if (noteBody) {
                noteTitle.textContent = clip ? clip.caption || `Shot ${idx + 1}` : 'Timeline gap';
                noteBody.textContent = clip ? clip.note?.replace(/\n[ \t]*\n+/g, '\n') || 'No notes for this shot.' : '';
                noteBody.scrollTop = 0;
            }
        }
    };

    const syncAudioTime = () => {
        if (!audioEl) return;
        try {
            if (Math.abs((audioEl.currentTime || 0) - time) > 0.001) audioEl.currentTime = Math.min(audioEl.duration || time, time);
        } catch { /* metadata not ready yet */ }
    };

    const seek = (t, clip = null) => {
        const snapped = snapFrame(t);
        const position = clip && (snapped < clip.start || snapped >= clip.end) ? clip.start : snapped;
        time = Math.max(0, Math.min(Math.max(total, targetSec || 0, genAudioEnd()), position));
        syncAudioTime();
        syncGenAudio();
        paint();
    };

    const stop = () => {
        playing = false;
        cancelAnimationFrame(raf);
        raf = 0;
        if (audioEl) { try { audioEl.pause(); } catch {} }
        syncGenAudio();
        const b = $('[data-tl-play]');
        b.innerHTML = '&#9654;';
        b.setAttribute('aria-label', 'Play');
        b.title = 'Play (Space)';
    };

    const tick = (now) => {
        const playEnd = Math.max(total, audioDur || 0, genAudioEnd());
        time = Math.min(playEnd, playFrom + (now - playAt) / 1000);
        syncGenAudio();
        paint();
        keepPlayheadVisible();
        if (time >= playEnd) { stop(); return; }
        raf = requestAnimationFrame(tick);
    };

    const play = () => {
        if (!clips.length) return;
        const playEnd = Math.max(total, audioDur || 0, genAudioEnd());
        if (time >= playEnd - 1e-6) time = 0;
        playing = true;
        playFrom = time;
        playAt = performance.now();
        if (audioEl) {
            syncAudioTime();
            audioEl.play().catch(() => {});
        }
        syncGenAudio();
        const b = $('[data-tl-play]');
        b.innerHTML = '&#10074;&#10074;';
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
        syncInspector();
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

    const addMarkerAtPlayhead = () => {
        const t = round2(time);
        const existing = markers.find((m) => Math.abs(m.time - t) < 0.05);
        if (existing) return;
        markers = normalizeTimelineMarkers([...markers, { id: `m-${Date.now()}`, type: 'marker', time: t, title: `Beat ${markers.length + 1}`, color: 'amber' }]);
        renderTracks();
        onMarkersChange?.(markers);
    };

    const splitAtPlayhead = () => {
        if (!onSplitClip) return;
        const idx = clipIndexAt(clips, time);
        const c = clips[idx];
        if (!c) return;
        const splitLocal = round2(time - (c.boardOffset || 0));
        const localStart = round2(c.start - (c.boardOffset || 0));
        const localEnd = round2(c.end - (c.boardOffset || 0));
        if (splitLocal <= localStart + MIN_CLIP_SECONDS || splitLocal >= localEnd - MIN_CLIP_SECONDS) return;
        onSplitClip(c, splitLocal);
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

    // Toolbar events
    $('[data-tl-play]').onclick = () => (playing ? stop() : play());
    $('[data-tl-prev]').onclick = () => step(-1);
    $('[data-tl-next]').onclick = () => step(1);
    $('[data-tl-zoom-in]').onclick = () => applyZoom(zoom * ZOOM_STEP);
    $('[data-tl-zoom-out]').onclick = () => applyZoom(zoom / ZOOM_STEP);
    $('[data-tl-split]')?.addEventListener('click', splitAtPlayhead);
    $('[data-tl-marker]')?.addEventListener('click', addMarkerAtPlayhead);
    const layerBtn = $('[data-tl-add-layer]');
    const layerMenu = $('[data-tl-layer-menu]');
    const audioFileInput = $('[data-tl-audio-file]');
    const closeLayerMenu = () => {
        layerMenu?.classList.add('hidden');
        layerBtn?.setAttribute('aria-expanded', 'false');
    };
    layerBtn?.addEventListener('click', (e) => {
        e.stopPropagation();
        const open = layerMenu?.classList.toggle('hidden') === false;
        layerBtn.setAttribute('aria-expanded', String(open));
    });
    $('[data-tl-add-text-layer]')?.addEventListener('click', () => {
        closeLayerMenu();
        const id = `layer-${Date.now().toString(36)}`;
        layers.push({ id, kind: 'text', name: `Overlay ${layers.length + 1}`, text: `Overlay ${layers.length + 1}`, start: round2(time), duration: round2(Math.min(2.5, Math.max(0.5, total - time) || 2)) });
        renderTracks();
        paint();
        onLayersChange?.(layers);
    });
    $('[data-tl-add-audio-layer]')?.addEventListener('click', () => {
        closeLayerMenu();
        audioFileInput?.click();
    });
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
    $('[data-tl-extra-layers]')?.addEventListener('dblclick', (e) => {
        const row = e.target.closest('[data-tl-layer-id]');
        if (!row) return;
        e.stopPropagation();
        const layer = layers.find((l) => l.id === row.dataset.tlLayerId);
        if (!layer) return;
        const next = window.prompt('Overlay text:', layer.text || '');
        if (next == null) return;
        layer.text = next.trim() || layer.text;
        renderTracks();
        paint();
        onLayersChange?.(layers);
    });
    $('[data-tl-extra-layers]')?.addEventListener('contextmenu', (e) => {
        const row = e.target.closest('[data-tl-layer-id]');
        if (!row) return;
        e.preventDefault();
        e.stopPropagation();
        layers = layers.filter((l) => l.id !== row.dataset.tlLayerId);
        renderTracks();
        paint();
        onLayersChange?.(layers);
    });
    el.addEventListener('click', () => closeLayerMenu());
    $('[data-tl-snap]')?.addEventListener('click', (e) => {
        snapEnabled = !snapEnabled;
        e.currentTarget.setAttribute('aria-pressed', String(snapEnabled));
    });
    $('[data-tl-ripple]')?.addEventListener('click', (e) => {
        rippleEnabled = !rippleEnabled;
        e.currentTarget.setAttribute('aria-pressed', String(rippleEnabled));
    });
    $('[data-tl-mute]')?.addEventListener('click', (e) => {
        muted = !muted;
        if (audioEl) audioEl.muted = muted;
        genAudio.forEach((entry) => { entry.el.muted = muted; });
        e.currentTarget.setAttribute('aria-pressed', String(muted));
        e.currentTarget.textContent = muted ? 'Muted' : 'Audio';
    });
    $('[data-tl-export]')?.addEventListener('click', (e) => {
        onExportMp4?.({ clips, total, targetDuration: targetSec, audio, button: e.currentTarget });
    });
    $('[data-tl-target]')?.addEventListener('change', (e) => {
        const raw = e.currentTarget.value.trim();
        const val = raw === '' ? null : round2(Number(raw));
        targetSec = val && val > 0 ? val : null;
        e.currentTarget.value = targetSec != null ? String(targetSec) : '';
        refreshScaleAndRender();
        onTargetDurationChange?.(targetSec);
    });

    // Selected clip inspector events
    inspStart?.addEventListener('change', () => {
        const c = clips[selectedIndex];
        if (!c) return;
        const s = Math.max(0, Number(inspStart.value) || 0) + (c.boardOffset || 0);
        applyClipBounds(selectedIndex, s, Math.max(s + MIN_CLIP_SECONDS, c.end), { ripple: false, commit: true });
    });
    inspEnd?.addEventListener('change', () => {
        const c = clips[selectedIndex];
        if (!c) return;
        const endVal = Math.max(0, Number(inspEnd.value) || 0) + (c.boardOffset || 0);
        applyClipBounds(selectedIndex, c.start, endVal, { ripple: rippleEnabled, commit: true });
    });
    inspDur?.addEventListener('change', () => {
        const c = clips[selectedIndex];
        if (!c) return;
        const dur = Math.max(MIN_CLIP_SECONDS, Number(inspDur.value) || MIN_CLIP_SECONDS);
        applyClipBounds(selectedIndex, c.start, c.start + dur, { ripple: rippleEnabled, commit: true });
    });
    $('[data-tl-move-left]')?.addEventListener('click', () => reorderSelected(-1));
    $('[data-tl-move-right]')?.addEventListener('click', () => reorderSelected(1));

    // Markers click / right-click delete
    markersLayer.addEventListener('click', (e) => {
        const btn = e.target.closest('[data-tl-marker-id]');
        if (!btn) return;
        e.stopPropagation();
        const m = markers.find((x) => x.id === btn.dataset.tlMarkerId);
        if (m) { if (playing) stop(); seek(m.time); }
    });
    markersLayer.addEventListener('contextmenu', (e) => {
        const btn = e.target.closest('[data-tl-marker-id]');
        if (!btn) return;
        e.preventDefault();
        e.stopPropagation();
        markers = markers.filter((x) => x.id !== btn.dataset.tlMarkerId);
        renderTracks();
        onMarkersChange?.(markers);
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
    $('[data-tl-edit-shot]')?.addEventListener('click', (e) => openShot(selectedIndex, e.currentTarget));
    track.addEventListener('dblclick', (e) => {
        if (e.target.closest('[data-tl-trim]')) return;
        const block = e.target.closest('[data-tl-clip], [data-tl-cap]');
        if (!block) return;
        const index = Number(block.dataset.tlClip ?? block.dataset.tlCap);
        openShot(index, captionsRow.querySelector(`[data-tl-cap="${index}"]`));
    });

    // Pointer interaction on track: trim handles, clip select, or playhead scrub
    track.addEventListener('pointerdown', (e) => {
        if (e.button !== 0 || e.target.closest('button')) return;
        const handle = e.target.closest('[data-tl-trim]');
        if (handle) {
            e.preventDefault();
            e.stopPropagation();
            if (playing) stop();
            const idx = Number(handle.dataset.tlClipIdx);
            selectClip(idx);
            dragEdit = {
                mode: handle.dataset.tlTrim === 'l' ? 'trim-l' : 'trim-r',
                index: idx,
                pointerId: e.pointerId,
                origClips: clips.map((c) => ({ start: c.start, end: c.end, duration: c.duration })),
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
            const idx = dragEdit.index;
            const orig = dragEdit.origClips[idx];
            const pxPerSec = (track.clientWidth || 1) / Math.max(0.1, projectDuration);
            const snapThresh = 10 / Math.max(1, pxPerSec);
            let snappedT = snapFrame(rawT);
            let guide = null;
            if (snapEnabled) {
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
            const idx = dragEdit.index;
            const changed = [];
            clips.forEach((c, i) => {
                const o = dragEdit.origClips[i];
                if (Math.abs(c.start - o.start) >= 0.005 || Math.abs(c.end - o.end) >= 0.005) changed.push(i);
            });
            dragEdit = null;
            if (changed.length) persistChangedClips(changed);
            return;
        }
        if (scrubbing === e.pointerId) scrubbing = null;
    };
    track.addEventListener('pointerup', endPointer);
    track.addEventListener('pointercancel', endPointer);
    scroll.addEventListener('scroll', drawRuler, { passive: true });

    el.addEventListener('keydown', (e) => {
        if (e.target.closest('input, textarea, select, [data-tl-note]')) return;
        if (e.target.closest('button') && (e.key === ' ' || e.key === 'Enter')) return;
        if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') { e.preventDefault(); step((e.key === 'ArrowLeft' ? -1 : 1) * (e.shiftKey ? FPS : 1)); }
        else if (e.key === ' ') { e.preventDefault(); playing ? stop() : play(); }
        else if (e.key === 'Home') { e.preventDefault(); if (playing) stop(); seek(0); keepPlayheadVisible(); }
        else if (e.key === 'End') { e.preventDefault(); if (playing) stop(); seek(total); keepPlayheadVisible(); }
        else if (e.key === 'm' || e.key === 'M') { e.preventDefault(); addMarkerAtPlayhead(); }
        else if (e.key === 's' || e.key === 'S') { e.preventDefault(); splitAtPlayhead(); }
    });

    const resize = typeof ResizeObserver === 'function' ? new ResizeObserver(() => drawRuler()) : null;
    resize?.observe(scroll);

    renderTracks();
    applyZoom(zoom, 0);
    paint();

    return {
        el, clips, total,
        setAudio(info) {
            if (!info?.url) return;
            attachAudioElement(info);
            refreshScaleAndRender();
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
            stop(); resize?.disconnect();
            if (audioEl) { audioEl.src = ''; audioEl = null; }
            genAudio.forEach((entry) => { try { entry.el.pause(); entry.el.src = ''; } catch {} });
            genAudio.clear();
            el.remove();
        },
    };
}
