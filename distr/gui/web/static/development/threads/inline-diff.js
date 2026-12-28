// Reusable syntax-highlighted inline diff & test-summary renderer for Development Threads.
// Powered by diff-engine.js so transcript inline previews, inspector diffs, and the
// Diff Studio drawer share one consistent color-coding and word-diff contract.

import {
    detectLanguage,
    enrichHunkLines,
    renderLineHtml,
} from './diff-engine.js?v=20261222-wave1';

export function findReviewFile(context, filePath) {
    const files = context?.changeReview?.review_files;
    if (!Array.isArray(files) || !files.length) return null;
    const raw = String(filePath || '').trim();
    if (!raw) return files[0];
    const exact = files.find((item) => item.path === raw);
    if (exact) return exact;
    const normalized = raw.replace(/^\.?\//, '');
    return (
        files.find((item) => String(item.path || '').replace(/^\.?\//, '') === normalized) ||
        files.find((item) => String(item.path || '').endsWith('/' + normalized)) ||
        null
    );
}

export function renderCompactInlineDiffHtml(file, { maxLines = 24, escapeHtml } = {}) {
    const esc = typeof escapeHtml === 'function'
        ? escapeHtml
        : (v) => String(v == null ? '' : v)
            .replaceAll('&', '&amp;')
            .replaceAll('<', '&lt;')
            .replaceAll('>', '&gt;')
            .replaceAll('"', '&quot;');

    if (!file) {
        return '<div class="inline-diff-empty">Line diff is loading or unavailable for this file.</div>';
    }
    if (file.binary) {
        return '<div class="inline-diff-empty">Binary file changed. Line diff is not available.</div>';
    }
    const hunks = Array.isArray(file.hunks) ? file.hunks : [];
    if (!hunks.length) {
        return '<div class="inline-diff-empty">No textual line diff available for this file.</div>';
    }

    const lang = detectLanguage(file.path || '', file.language || '');
    let totalLines = 0;
    let renderedLines = 0;
    const hunkBlocks = [];

    for (const hunk of hunks) {
        const rawLines = Array.isArray(hunk.lines) ? hunk.lines : [];
        totalLines += rawLines.length;
        if (renderedLines >= maxLines) continue;
        const enriched = enrichHunkLines(rawLines);
        const remaining = maxLines - renderedLines;
        const visible = enriched.slice(0, remaining);
        renderedLines += visible.length;
        const rowsHtml = visible
            .map((line) => {
                const kind = line.kind === 'add' ? 'add' : line.kind === 'del' ? 'del' : line.kind === 'meta' ? 'meta' : 'context';
                const marker = kind === 'add' ? '+' : kind === 'del' ? '-' : kind === 'meta' ? '\\' : ' ';
                const markClass = kind === 'add' ? 'diff-word-add' : kind === 'del' ? 'diff-word-del' : '';
                const codeHtml = renderLineHtml(line.content || '', lang, line.wordParts, markClass, esc);
                const lineNum = line.new_line ?? line.old_line ?? '';
                const lnBtn = lineNum !== ''
                    ? `<button type="button" class="inline-diff-ln inline-diff-ln-btn" data-inline-comment-trigger data-comment-path="${esc(file.path || '')}" data-comment-line="${esc(lineNum)}" title="Comment on ${esc(file.path || '')}:${esc(lineNum)}">${esc(lineNum)}</button>`
                    : `<span class="inline-diff-ln"></span>`;
                return `<div class="inline-diff-line ${kind}"><span class="inline-diff-ln">${line.old_line ?? ''}</span>${lnBtn}<span class="inline-diff-marker" aria-hidden="true">${marker}</span><code class="inline-diff-code">${codeHtml || ' '}</code></div>`;
            })
            .join('');
        hunkBlocks.push(
            `<div class="inline-diff-hunk"><div class="inline-diff-hunk-header">${esc(hunk.header || '')}</div>${rowsHtml}</div>`
        );
    }

    const truncated = totalLines > renderedLines;
    const footerInfo = truncated
        ? `Showing ${renderedLines} of ${totalLines} changed lines`
        : `${totalLines} ${totalLines === 1 ? 'line' : 'lines'}`;

    return `<div class="inline-diff-panel code-diff-surface" data-inline-diff-path="${esc(file.path || '')}">
        <div class="inline-diff-header">
            <span class="inline-diff-path" title="${esc(file.path || '')}">${esc(file.path || 'Changed file')}</span>
            <span class="inline-diff-counts"><b>+${Number(file.additions || 0)}</b><i>-${Number(file.deletions || 0)}</i></span>
            <button type="button" class="inline-diff-studio-btn" data-open-diff-drawer="${esc(file.path || '')}">Open in Diff Studio</button>
        </div>
        <div class="inline-diff-body">${hunkBlocks.join('')}</div>
        <div class="inline-diff-footer"><span>${esc(footerInfo)}</span></div>
    </div>`;
}

export function parseTestSummaryBadge(text) {
    const raw = String(text || '');
    if (!raw) return null;
    // Match pytest / vitest / jest / playwright summaries
    const passedMatch = raw.match(/\b(\d+)\s+passed\b/i);
    const failedMatch = raw.match(/\b(\d+)\s+failed\b/i);
    const errorMatch = raw.match(/\b(\d+)\s+errors?\b/i);
    if (!passedMatch && !failedMatch && !errorMatch) return null;
    const passed = passedMatch ? Number(passedMatch[1]) : 0;
    const failed = (failedMatch ? Number(failedMatch[1]) : 0) + (errorMatch ? Number(errorMatch[1]) : 0);
    const durMatch = raw.match(/\bin\s+(\d+(?:\.\d+)?s)\b/i);
    const parts = [];
    if (passedMatch) parts.push(`${passed} passed`);
    if (failed > 0) parts.push(`${failed} failed`);
    if (durMatch) parts.push(durMatch[1]);
    return {
        label: parts.join(' · '),
        ok: failed === 0 && passed > 0,
        passed,
        failed,
    };
}

const HIGH_IMPACT_PATTERNS = [
    { re: /\bgit\s+push\b/i, label: 'git push' },
    { re: /\brm\s+-rf\b/i, label: 'destructive rm' },
    { re: /\bdrop\s+table\b/i, label: 'schema drop' },
    { re: /\b(?:migrate|alembic|makemigrations)\b/i, label: 'migration' },
    { re: /\b(?:production|prod\b|deploy)\b/i, label: 'production' },
];

export function detectBlastRadiusBadge({ command = '', detail = '', files = [] } = {}) {
    const signal = `${command}\n${detail}`;
    for (const rule of HIGH_IMPACT_PATTERNS) {
        if (rule.re.test(signal)) {
            return { label: rule.label, tone: 'warn' };
        }
    }
    if (Array.isArray(files) && files.length > 5) {
        return { label: `${files.length} files`, tone: 'warn' };
    }
    return null;
}

export function extractVisualReceipts(event) {
    const meta = event?.metadata || {};
    const raw = [];
    if (Array.isArray(meta.screenshots)) raw.push(...meta.screenshots);
    if (Array.isArray(meta.artifact_urls)) raw.push(...meta.artifact_urls);
    if (typeof meta.screenshot_url === 'string' && meta.screenshot_url) raw.push(meta.screenshot_url);
    return raw
        .map((item) => (typeof item === 'string' ? { url: item, label: 'Screenshot' } : { url: item?.url || item?.src || '', label: item?.label || item?.title || 'Screenshot' }))
        .filter((item) => item.url && (/^(?:https?:\/\/|\/|data:image\/)/i.test(item.url)));
}
