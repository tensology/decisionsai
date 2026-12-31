// Structured response formatter:
// 1. De-mashes inline progress checkpoints ("10% done...40% done...100% done.") into a
//    clean collapsible Progress timeline so the main answer reads like human prose.
// 2. Upgrades file paths (backticks, file:// URLs, bare workspace paths with :line)
//    into clickable File Peek chips.
// 3. Extracts referenced images, videos, and audio into a compact clickable Media Strip.

import { toolIconSvg } from './tool-icons.js?v=20261230-ux100x';

const IMAGE_EXT_RE = /\.(?:png|jpe?g|webp|gif|avif|svg)$/i;
const VIDEO_EXT_RE = /\.(?:mp4|webm|mov|m4v)$/i;
const AUDIO_EXT_RE = /\.(?:wav|mp3|m4a|ogg|oga|opus|aac|flac)$/i;
const CODE_FILE_EXT_RE = /\.(?:py|js|mjs|cjs|ts|tsx|jsx|css|scss|html|htm|json|yaml|yml|toml|md|txt|sql|sh|zsh|go|rs|rb|php|java|kt|swift|c|cpp|h|env|ini|cfg|csv|xml|log)$/i;

/**
 * Split mashed inline progress updates (e.g. "10% done. Checking...40% done. Sync...100% done. Final...")
 * into `{ progress: [{pct, text}], body: string }`.
 */
export function splitProgressUpdates(rawText) {
    const text = String(rawText || '');
    if (!text) return { progress: [], body: '' };

    // Match 2+ inline percentage progress markers in the same message.
    const markerRe = /(?:^|(?<=[.!?])|\s)(\d{1,3}%\s*[Dd]one\.?)\s*/g;
    const matches = Array.from(text.matchAll(markerRe));
    const percentages = matches.map(match => parseInt(match[1], 10));
    if (matches.length < 2 || matches[0]?.index !== 0 || /```|~~~|^\s*>/m.test(text) || percentages.at(-1) !== 100 || percentages.some((pct, index) => pct < 0 || pct > 100 || (index > 0 && pct <= percentages[index - 1]))) {
        // Also strip a single leading "100% Done." prefix cleanly if followed by prose,
        // without discarding the actual sentence.
        return { progress: [], body: text };
    }

    const progress = [];
    let body = '';
    const leading = text.slice(0, matches[0].index).trim();
    if (leading) {
        progress.push({ pct: 0, text: leading });
    }

    for (let i = 0; i < matches.length; i += 1) {
        const m = matches[i];
        const pctNum = parseInt(m[1], 10);
        const start = m.index + m[0].length;
        const end = i + 1 < matches.length ? matches[i + 1].index : text.length;
        const segment = text.slice(start, end).trim();

        if (i === matches.length - 1) {
            // The final checkpoint (usually 100% done) holds the actual user-facing answer.
            body = segment;
        } else if (segment) {
            progress.push({ pct: Number.isFinite(pctNum) ? pctNum : null, text: segment });
        }
    }

    // If the final segment was empty, fall back to original text so we never lose content.
    if (!body) return { progress: [], body: text };

    // Repair missing sentence spaces like "run.Cluster" -> "run. Cluster"
    const cleanSentence = (s) =>
        String(s || '').replace(/([.!?])([A-Z])/g, '$1 $2').trim();

    return {
        progress: progress.map((item) => ({ ...item, text: cleanSentence(item.text) })),
        body: cleanSentence(body),
    };
}

export function separateStructuredProgress(rawText, { structuredProgress = null, isLive = false } = {}) {
    const text = String(rawText || '');
    if (Array.isArray(structuredProgress) && structuredProgress.length) {
        const progress = structuredProgress
            .map((item) => {
                if (typeof item === 'string') return { pct: null, text: item.trim() };
                if (!item || typeof item !== 'object') return null;
                const label = String(item.text || item.message || item.summary || item.label || '').trim();
                if (!label) return null;
                const pct = Number(item.pct ?? item.percent ?? item.progress);
                return { pct: Number.isFinite(pct) && pct >= 0 && pct <= 100 ? Math.round(pct) : null, text: label };
            })
            .filter(Boolean);
        if (progress.length) {
            return { progress, body: text, provenance: 'structured' };
        }
    }
    if (isLive) {
        return { progress: [], body: text, provenance: 'none' };
    }
    const legacy = splitProgressUpdates(text);
    return {
        ...legacy,
        provenance: legacy.progress.length ? 'legacy' : 'none',
    };
}

export function renderProgressTimelineHtml(progress, { escapeHtml, key = 'progress', provenance = 'legacy' } = {}) {
    if (!Array.isArray(progress) || !progress.length) return '';
    const esc = escapeHtml || ((v) => String(v ?? ''));
    const rows = progress
        .map((item) => {
            const pct = item.pct != null && item.pct > 0 ? `<span class="resp-progress-pct">${item.pct}%</span>` : '<span class="resp-progress-dot" aria-hidden="true"></span>';
            return `<li class="resp-progress-row">${pct}<span class="resp-progress-text">${esc(item.text)}</span></li>`;
        })
        .join('');
    return `<details class="resp-progress-disclosure" data-activity-key="${esc(key)}" data-progress-provenance="${esc(provenance)}"><summary><span class="resp-progress-icon" aria-hidden="true">${toolIconSvg('tests')}</span><span>Progress log</span><span class="resp-progress-count">${progress.length} ${progress.length === 1 ? 'update' : 'updates'}</span><span class="turn-activity-chevron" aria-hidden="true">›</span></summary><ol class="resp-progress-list">${rows}</ol></details>`;
}

export function parseFileRef(raw) {
    const cleaned = String(raw || '').trim().replace(/^file:\/\//i, '');
    if (!cleaned || /^https?:\/\//i.test(cleaned) || cleaned.length > 260) return null;
    const match = cleaned.match(/^([^\s"'<>]+?)(?::(\d+)(?:-\d+)?)?(?:#L(\d+)(?:-L?\d+)?)?$/);
    if (!match) return null;
    const path = match[1];
    const line = Number(match[2] || match[3] || 1);
    const hasSlash = path.includes('/');
    const hasKnownExt =
        IMAGE_EXT_RE.test(path) ||
        VIDEO_EXT_RE.test(path) ||
        AUDIO_EXT_RE.test(path) ||
        CODE_FILE_EXT_RE.test(path);
    if (!hasKnownExt) return null;
    // Avoid turning domain names like "example.com" or version strings "v1.2" into file chips.
    if (!hasSlash && /\.(?:com|org|net|io|ai|co|za|dev|app)$/i.test(path)) return null;
    const kind = IMAGE_EXT_RE.test(path)
        ? 'image'
        : VIDEO_EXT_RE.test(path)
        ? 'video'
        : AUDIO_EXT_RE.test(path)
        ? 'audio'
        : 'file';
    const basename = path.split('/').pop() || path;
    return { path, line: Number.isFinite(line) && line > 0 ? line : 1, kind, basename };
}

export function renderInlineFileChipHtml(ref, { escapeHtml, label = '' } = {}) {
    const esc = escapeHtml || ((v) => String(v ?? ''));
    const display = label || (ref.line > 1 ? `${ref.basename}:${ref.line}` : ref.basename);
    const iconKind =
        ref.kind === 'image'
            ? 'nano_banana'
            : ref.kind === 'video'
            ? 'video'
            : ref.kind === 'audio'
            ? 'audio'
            : 'file';
    const attr =
        ref.kind === 'image' || ref.kind === 'video' || ref.kind === 'audio'
            ? `data-media-preview-path="${esc(ref.path)}" data-media-preview-kind="${esc(ref.kind)}" data-media-preview-label="${esc(ref.basename)}"`
            : `data-file-peek-path="${esc(ref.path)}" data-file-peek-line="${ref.line}"`;
    return `<button type="button" class="inline-file-chip kind-${esc(ref.kind)}" ${attr} title="Open ${esc(ref.path)}${ref.line > 1 ? ` at line ${ref.line}` : ''}">${toolIconSvg(iconKind, 'inline-file-chip-icon')}<span>${esc(display)}</span></button>`;
}

/**
 * Extract unique image/video/audio paths mentioned in a response so we can show
 * a compact clickable Media & Artifacts strip directly under the reply.
 */
export function extractResponseMediaArtifacts(text, projectId) {
    const raw = String(text || '');
    if (!raw || !projectId) return [];
    const found = new Map();
    const candidates = [];

    // 1. Markdown links: [label](file:///path.mp4) or [label](path.png)
    for (const m of raw.matchAll(/\[([^\]]+)\]\(([^)\s]+)\)/g)) {
        candidates.push({ label: m[1], path: m[2] });
    }
    // 2. Backticked paths: `tmp/video.mp4`
    for (const m of raw.matchAll(/`([^`\n]+)`/g)) {
        candidates.push({ label: '', path: m[1] });
    }
    // 3. Bare absolute or relative media paths
    for (const m of raw.matchAll(/(?:^|[\s(])((?:\/[\w./-]+|[\w.-]+\/[\w./-]+)\.(?:png|jpe?g|webp|gif|mp4|webm|mov|m4v|wav|mp3|m4a|ogg))\b/gi)) {
        candidates.push({ label: '', path: m[1] });
    }

    for (const cand of candidates) {
        const ref = parseFileRef(cand.path);
        if (!ref || ref.kind === 'file') continue;
        if (found.has(ref.path)) continue;
        const url = `/api/projects/${encodeURIComponent(String(projectId))}/files/media?path=${encodeURIComponent(ref.path)}`;
        found.set(ref.path, {
            ...ref,
            label: cand.label || ref.basename,
            url,
        });
    }
    return Array.from(found.values()).slice(0, 8);
}

export function renderMediaArtifactsStripHtml(artifacts, { escapeHtml } = {}) {
    if (!Array.isArray(artifacts) || !artifacts.length) return '';
    const esc = escapeHtml || ((v) => String(v ?? ''));
    const cards = artifacts
        .map((art) => {
            if (art.kind === 'image') {
                return `<button type="button" class="response-media-card kind-image" data-media-preview-path="${esc(art.path)}" data-media-preview-kind="image" data-media-preview-label="${esc(art.label)}" data-media-preview-url="${esc(art.url)}" title="Preview ${esc(art.path)}">
                    <img src="${esc(art.url)}" alt="${esc(art.label)}" loading="lazy">
                    <span class="response-media-caption">${esc(art.label)}</span>
                </button>`;
            }
            if (art.kind === 'video') {
                return `<button type="button" class="response-media-card kind-video" data-media-preview-path="${esc(art.path)}" data-media-preview-kind="video" data-media-preview-label="${esc(art.label)}" data-media-preview-url="${esc(art.url)}" title="Play ${esc(art.path)}">
                    <span class="response-media-play-badge" aria-hidden="true">${toolIconSvg('video')}</span>
                    <span class="response-media-meta"><strong>${esc(art.label)}</strong><small>Click to play video</small></span>
                </button>`;
            }
            return `<button type="button" class="response-media-card kind-audio" data-media-preview-path="${esc(art.path)}" data-media-preview-kind="audio" data-media-preview-label="${esc(art.label)}" data-media-preview-url="${esc(art.url)}" title="Play ${esc(art.path)}">
                <span class="response-media-play-badge" aria-hidden="true">${toolIconSvg('audio')}</span>
                <span class="response-media-meta"><strong>${esc(art.label)}</strong><small>Click to play audio</small></span>
            </button>`;
        })
        .join('');
    return `<div class="response-media-strip" role="group" aria-label="Linked media artifacts">${cards}</div>`;
}
