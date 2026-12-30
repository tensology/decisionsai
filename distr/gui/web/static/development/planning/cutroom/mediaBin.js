// Media bin helpers for CutRoom (slice 16-T1).
// Pure functions keep media classification, track compatibility, layer creation,
// and waveform markup testable without a DOM.

const KIND_LABELS = {
    audio: 'Audio',
    video: 'Video',
    image: 'Image',
    svg: 'SVG',
    captions: 'Captions',
    document: 'Doc',
};

const TRACKS = {
    audio: { id: 'audio', label: 'Audio track' },
    visual: { id: 'visual', label: 'Overlay track' },
};

export const BIN_FILTERS = [
    { id: 'all', label: 'All' },
    { id: 'video', label: 'Video' },
    { id: 'image', label: 'Images' },
    { id: 'audio', label: 'Audio' },
];

export function mediaKindOf(item) {
    const raw = String(item?.kind || '').toLowerCase();
    if (KIND_LABELS[raw]) return raw;
    const ext = String(item?.rel_path || item?.name || item?.url || '').toLowerCase().split('?')[0].split('.').pop();
    if (['mp3', 'wav', 'm4a', 'ogg', 'flac', 'aac'].includes(ext)) return 'audio';
    if (['mp4', 'mov', 'm4v', 'webm'].includes(ext)) return 'video';
    if (['png', 'jpg', 'jpeg', 'webp', 'gif'].includes(ext)) return 'image';
    if (ext === 'svg') return 'svg';
    if (['vtt', 'srt'].includes(ext)) return 'captions';
    return 'document';
}

export function mediaKindLabel(kind) {
    return KIND_LABELS[kind] || 'File';
}

// How the media bin renders a file tile: visual thumbnail, video frame, audio waveform, or type badge.
export function thumbnailKindFor(kind) {
    if (kind === 'image' || kind === 'svg') return 'image';
    if (kind === 'video') return 'video';
    if (kind === 'audio') return 'waveform';
    return 'badge';
}

export function formatMediaSize(bytes) {
    const n = Number(bytes);
    if (!Number.isFinite(n) || n <= 0) return '';
    if (n < 1024) return `${Math.round(n)} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

// Audio files attach to the audio track; images/SVGs/videos attach to the overlay track.
// Captions stay a follow-up slice, and documents have no timeline track.
export function compatibleTracksForKind(kind) {
    if (kind === 'audio') return [{ ...TRACKS.audio }];
    if (kind === 'image' || kind === 'svg' || kind === 'video') return [{ ...TRACKS.visual }];
    return [];
}

export function normalizeMediaItem(item, index = 0) {
    if (!item || typeof item !== 'object') return null;
    const rel = String(item.rel_path || item.path || '').trim();
    const url = String(item.url || '').trim();
    if (!rel && !url) return null;
    const kind = mediaKindOf(item);
    const name = String(item.name || rel.split('/').pop() || url.split('/').pop() || `Media ${index + 1}`);
    return {
        key: rel || url,
        name,
        rel_path: rel,
        url,
        kind,
        kindLabel: mediaKindLabel(kind),
        sizeLabel: formatMediaSize(item.size),
        filter: kind === 'svg' ? 'image' : kind,
        addable: compatibleTracksForKind(kind).length > 0,
    };
}

export function mediaItemMatchesFilter(item, filter) {
    if (!filter || filter === 'all') return true;
    return item?.filter === filter;
}

export function uploadCategoryFor(nameOrType = '') {
    const value = String(nameOrType || '').toLowerCase();
    if (/\.(png|jpe?g|webp|gif|svg)$/.test(value) || value.startsWith('image/')) return 'images';
    if (/\.(mp4|mov|webm|m4v)$/.test(value) || value.startsWith('video/')) return 'videos';
    if (/\.(mp3|wav|m4a|ogg|flac|aac)$/.test(value) || value.startsWith('audio/')) return 'audio';
    if (/\.(vtt|srt)$/.test(value) || value === 'text/vtt') return 'captions';
    return 'assets';
}

export function defaultMediaDuration(kind, { total = 0, waveformDuration = 0 } = {}) {
    if (kind === 'audio' && Number(waveformDuration) > 0) {
        return Math.max(0.2, Math.round(Number(waveformDuration) * 100) / 100);
    }
    const fallback = Number(total) > 0 ? Math.min(4, Number(total)) : 4;
    return Math.max(0.2, Math.round(fallback * 100) / 100);
}

export function buildMediaLayer(item, { id, start = 0, duration = 4, track = null } = {}) {
    const norm = normalizeMediaItem(item);
    if (!norm) return null;
    const tracks = compatibleTracksForKind(norm.kind);
    const chosen = track ? tracks.find((t) => t.id === track) : tracks[0];
    if (!chosen) return null;
    const startSec = Math.max(0, Math.round((Number(start) || 0) * 100) / 100);
    const durSec = Math.max(0.2, Math.round((Number(duration) || 4) * 100) / 100);
    const base = {
        id: id || `${norm.kind}-${Date.now().toString(36)}`,
        name: norm.name,
        media_path: norm.rel_path || norm.url,
        start: startSec,
        duration: durSec,
        lane: chosen.id === 'audio' ? 'Audio' : 'Media',
    };
    if (chosen.id === 'audio') {
        return {
            ...base,
            kind: 'audio',
            stem: 'music',
            source_start: 0,
            volume: 1,
            fade_in: 0,
            fade_out: 0,
            muted: false,
        };
    }
    return {
        ...base,
        kind: norm.kind === 'video' ? 'video' : 'image',
        x: 50,
        y: 50,
        width_pct: 40,
        opacity: 1,
        animation: 'fade',
        exit_animation: 'auto',
        anim_in_s: 0.45,
    };
}

export function waveformSvgFromPeaks(peaks, { samples = 80, height = 24, className = 'shot-tl-bin-wave-svg' } = {}) {
    const all = Array.isArray(peaks) ? peaks : [];
    if (!all.length) return '';
    const step = Math.max(1, Math.floor(all.length / samples));
    const sampled = all.filter((_, idx) => idx % step === 0);
    if (!sampled.length) return '';
    const bars = sampled.map((pk, idx) => {
        const h = Math.max(2, Math.round(Math.min(1, Number(pk) || 0) * (height - 4)));
        const y = Math.round((height - h) / 2);
        return `<rect x="${idx * 2}" y="${y}" width="1.3" height="${h}" rx="0.6"/>`;
    }).join('');
    return `<svg class="${className}" viewBox="0 0 ${sampled.length * 2} ${height}" preserveAspectRatio="none" aria-hidden="true">${bars}</svg>`;
}
