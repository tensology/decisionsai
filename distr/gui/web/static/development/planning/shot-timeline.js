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
} = {}) {
    let { clips, duration: contentEnd } = layoutShots(shots);
    let targetSec = Number.isFinite(Number(targetDuration)) && Number(targetDuration) > 0 ? round2(targetDuration) : null;
    let markers = normalizeTimelineMarkers(initialMarkers);
    let layers = Array.isArray(initialLayers) ? initialLayers.map((l) => ({ ...l })) : [];
    let currentAudio = audio && audio.url ? { ...audio } : null;
    let audioDur = Number.isFinite(Number(currentAudio?.duration)) && Number(currentAudio.duration) > 0 ? Number(currentAudio.duration) : 0;

    const effectiveEnd = () => Math.max(contentEnd, targetSec || 0, audioDur || 0, 1 / FPS);
    let total = Math.max(contentEnd, 1 / FPS);
    let projectDuration = getTimelineProjectDuration(effectiveEnd());
    const minZoomFor = (dur) => Math.max(TIMELINE_MIN_ZOOM, Math.min(TIMELINE_MAX_ZOOM, getTimelineZoomForVisibleDuration(dur)));
    let minZoom = minZoomFor(projectDuration);
    let zoom = Math.max(minZoom, getTimelineInitialContentZoom(effectiveEnd()));

    let time = 0, playing = false, raf = 0, playFrom = 0, playAt = 0;
    let selectedIndex = clips.length ? 0 : -1;
    let snapEnabled = true;
    let rippleEnabled = true;
    let muted = false;
    let scrubbing = null;
    let dragEdit = null;
    const images = clips.map(() => '');

    let audioEl = null;
    const attachAudioElement = (info) => {
        if (audioEl) { try { audioEl.pause(); audioEl.src = ''; } catch {} audioEl = null; }
        currentAudio = info && info.url ? { ...info } : null;
        if (!currentAudio) { audioDur = 0; return; }
        audioEl = new Audio(currentAudio.url);
        audioEl.preload = 'metadata';
        audioEl.muted = muted;
        audioEl.addEventListener('loadedmetadata', () => {
            if (Number.isFinite(audioEl.duration) && audioEl.duration > 0) {
                audioDur = round2(audioEl.duration);
                refreshScaleAndRender();
            }
        });
    };
    if (currentAudio) attachAudioElement(currentAudio);

    const el = document.createElement('div');
    el.className = 'shot-tl';
    el.tabIndex = 0;
    el.setAttribute('role', 'group');
    el.setAttribute('aria-label', 'Storyboard timeline editor');
    el.innerHTML = `
        <div class="shot-tl-preview">
            <img data-tl-frame alt="" hidden>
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
        </div>
        <div class="shot-tl-scroll" data-tl-scroll>
            <div class="shot-tl-track" data-tl-track>
                <div class="shot-tl-ruler" data-tl-ruler></div>
                <div class="shot-tl-markers" data-tl-markers aria-label="Beat markers"></div>
                <div class="shot-tl-row shot-tl-frames" data-tl-frames aria-label="Shots"></div>
                <div class="shot-tl-row shot-tl-captions" data-tl-captions aria-label="Captions"></div>
                <div class="shot-tl-extra-layers" data-tl-extra-layers></div>
                <div class="shot-tl-row shot-tl-audio" data-tl-audio aria-label="Audio track"></div>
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
            const bg = images[i] ? `background-image:url(&quot;${String(images[i]).replace(/["\\]/g, '\\$&')}&quot;);` : '';
            const cls = ['shot-tl-clip', images[i] ? 'has-image' : '', i === selectedIndex ? 'is-selected' : ''].filter(Boolean).join(' ');
            return `<div class="${cls}" data-tl-clip="${i}" style="left:${pct(c.start)};width:${pct(c.duration)};${bg}" aria-label="${esc(c.caption || `Shot ${i + 1}`)}, ${esc(frameTimecode(c.start))} to ${esc(frameTimecode(c.end))}">
                <span class="shot-tl-handle shot-tl-handle-l" data-tl-trim="l" data-tl-clip-idx="${i}" title="Drag to trim start"></span>
                <span class="shot-tl-clip-clock">${esc(formatClock(c.start))}</span>
                <span class="shot-tl-clip-dur">${round2(c.duration).toFixed(2)}s</span>
                <span class="shot-tl-handle shot-tl-handle-r" data-tl-trim="r" data-tl-clip-idx="${i}" title="Drag to trim end"></span>
            </div>`;
        }).join('');
        captionsRow.innerHTML = clips.map((c, i) => `<div class="shot-tl-cap${i === selectedIndex ? ' is-selected' : ''}" data-tl-cap="${i}" style="left:${pct(c.start)};width:${pct(c.duration)}">${esc(c.caption || '')}</div>`).join('');
        const extraLayersEl = $('[data-tl-extra-layers]');
        if (extraLayersEl) {
            extraLayersEl.innerHTML = layers.map((layer) => {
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
        const muteBtn = $('[data-tl-mute]');
        if (muteBtn) muteBtn.hidden = !currentAudio?.url;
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
            const activeOverlay = layers.find((l) => {
                const s = Math.max(0, Number(l.start) || 0);
                const d = Math.max(0.5, Number(l.duration) || 2);
                return time >= s - 1e-6 && time < s + d - 1e-6;
            });
            overlayEl.textContent = activeOverlay?.text || '';
            overlayEl.hidden = !activeOverlay?.text;
        }
        if (idx !== shownIndex || (idx >= 0 && frameImg.getAttribute('src') !== (images[idx] || null))) {
            shownIndex = idx;
            el.querySelectorAll('.shot-tl-clip.is-current, .shot-tl-cap.is-current').forEach((n) => n.classList.remove('is-current'));
            if (idx >= 0) el.querySelectorAll(`[data-tl-clip="${idx}"], [data-tl-cap="${idx}"]`).forEach((n) => n.classList.add('is-current'));
            const src = idx >= 0 ? images[idx] : '';
            if (src) { frameImg.src = src; frameImg.hidden = false; } else { frameImg.removeAttribute('src'); frameImg.hidden = true; }
            frameImg.alt = idx >= 0 ? (clips[idx].caption || `Shot ${idx + 1}`) : '';
            noImage.hidden = idx < 0 || Boolean(src);
            captionEl.textContent = idx >= 0 ? (clips[idx].caption || '') : '';
        }
    };

    const syncAudioTime = () => {
        if (!audioEl) return;
        try {
            if (Math.abs((audioEl.currentTime || 0) - time) > 0.08) audioEl.currentTime = Math.min(audioEl.duration || time, time);
        } catch { /* metadata not ready yet */ }
    };

    const seek = (t) => {
        time = Math.max(0, Math.min(Math.max(total, targetSec || 0), snapFrame(t)));
        syncAudioTime();
        paint();
    };

    const stop = () => {
        playing = false;
        cancelAnimationFrame(raf);
        raf = 0;
        if (audioEl) { try { audioEl.pause(); } catch {} }
        const b = $('[data-tl-play]');
        b.innerHTML = '&#9654;';
        b.setAttribute('aria-label', 'Play');
        b.title = 'Play (Space)';
    };

    const tick = (now) => {
        const playEnd = Math.max(total, audioDur || 0);
        time = Math.min(playEnd, playFrom + (now - playAt) / 1000);
        paint();
        keepPlayheadVisible();
        if (time >= playEnd) { stop(); return; }
        raf = requestAnimationFrame(tick);
    };

    const play = () => {
        if (!clips.length) return;
        const playEnd = Math.max(total, audioDur || 0);
        if (time >= playEnd - 1e-6) time = 0;
        playing = true;
        playFrom = time;
        playAt = performance.now();
        if (audioEl && !muted) {
            syncAudioTime();
            audioEl.play().catch(() => {});
        }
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

    const selectClip = (idx) => {
        if (idx < 0 || idx >= clips.length) return;
        selectedIndex = idx;
        renderTracks();
        paint();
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

    // Pointer interaction on track: trim handles, clip select, or playhead scrub
    track.addEventListener('pointerdown', (e) => {
        if (e.button !== 0) return;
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
        const clipEl = e.target.closest('[data-tl-clip], [data-tl-cap]');
        if (clipEl) {
            const idx = Number(clipEl.dataset.tlClip ?? clipEl.dataset.tlCap);
            if (Number.isInteger(idx)) selectClip(idx);
        }
        e.preventDefault();
        if (playing) stop();
        scrubbing = e.pointerId;
        track.setPointerCapture?.(e.pointerId);
        seek(timeAt(e.clientX));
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
        if (e.target.closest('input, textarea, select')) return;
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
        setImage(index, src) {
            if (!clips[index] || !src) return;
            images[index] = src;
            const clip = el.querySelector(`[data-tl-clip="${index}"]`);
            if (clip) { clip.style.backgroundImage = `url("${String(src).replace(/["\\]/g, '\\$&')}")`; clip.classList.add('has-image'); }
            if (index === shownIndex) { shownIndex = -2; paint(); }
        },
        destroy() { stop(); resize?.disconnect(); if (audioEl) { audioEl.src = ''; audioEl = null; } el.remove(); },
    };
}
