// Plan board "Export PDF": builds one self-contained print document (no app chrome, sidebar or chat) and prints it
// from a hidden iframe. Pure builders take plain data so they can be checked without the running UI.
const esc = (value) => String(value == null ? '' : value).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const LANE_LABELS = { public: 'Public (Outside)', auth: 'Authentication', app: 'App (Logged-in)', backend: 'Backend / Admin', ajax: 'Ajax / API' };
const LANE_ORDER = ['public', 'auth', 'app', 'backend', 'ajax'];
const clip = (value, max) => { const text = String(value == null ? '' : value).trim(); return text.length > max ? text.slice(0, max - 1).trimEnd() + '\u2026' : text; };

export function fmtPdfSeconds(value) {
    const n = Number(value);
    if (!Number.isFinite(n)) return '0.00';
    return n.toFixed(2).replace(/0$/, '').replace(/\.$/, '.0');
}
export function planPdfDateLabel(now) {
    return (now || new Date()).toLocaleDateString('en-GB', { day: 'numeric', month: 'long', year: 'numeric' });
}

const CSS = [
    '@page { size: A4; margin: 14mm 12mm; }',
    '* { box-sizing: border-box; }',
    'html, body { margin: 0; padding: 0; }',
    'body { font: 10pt/1.4 -apple-system, "Segoe UI", Helvetica, Arial, sans-serif; color: #14213d; background: #fff; -webkit-print-color-adjust: exact; print-color-adjust: exact; }',
    'header.pdf-head { border-bottom: 2px solid #14213d; padding-bottom: 8px; margin-bottom: 12px; }',
    'header.pdf-head h1 { margin: 0; font-size: 20pt; }',
    'header.pdf-head p { margin: 2px 0 0; color: #5b6478; font-size: 9pt; }',
    '.pdf-stats { display: flex; flex-wrap: wrap; gap: 8px; margin: 0 0 14px; }',
    '.pdf-stat { border: 1px solid #c9d0de; border-radius: 6px; padding: 6px 12px; min-width: 90px; }',
    '.pdf-stat b { display: block; font-size: 15pt; }',
    '.pdf-stat span { font-size: 8pt; color: #5b6478; text-transform: uppercase; letter-spacing: .04em; }',
    'h2 { font-size: 13pt; margin: 16px 0 6px; padding-bottom: 3px; border-bottom: 1px solid #c9d0de; break-after: avoid; }',
    'h2 small { font-weight: 400; color: #5b6478; font-size: 9pt; margin-left: 6px; }',
    '.pdf-row { display: block; padding: 4px 0; border-bottom: 1px solid #eef0f5; break-inside: avoid; }',
    '.pdf-row .name { font-weight: 600; }',
    '.pdf-row .route { font: 8.5pt/1.3 ui-monospace, Menlo, Consolas, monospace; color: #3a4a6b; margin-left: 6px; }',
    '.pdf-badge { display: inline-block; font-size: 7pt; text-transform: uppercase; letter-spacing: .04em; border: 1px solid #c9d0de; border-radius: 8px; padding: 0 6px; margin-left: 6px; color: #5b6478; }',
    '.pdf-note { margin: 2px 0 0; color: #38405a; font-size: 9pt; white-space: pre-wrap; }',
    '.pdf-links { margin: 2px 0 0; color: #5b6478; font-size: 8pt; }',
    '.pdf-shot { display: flex; gap: 12px; padding: 8px 0; border-bottom: 1px solid #eef0f5; break-inside: avoid; }',
    '.pdf-frames { flex: 0 0 62mm; display: flex; flex-direction: column; gap: 4px; }',
    '.pdf-frames figure { margin: 0; }',
    '.pdf-frames img { display: block; width: 62mm; height: auto; border: 1px solid #c9d0de; border-radius: 3px; background: #f4f5f9; }',
    '.pdf-frames .pdf-frames-extra { display: flex; gap: 4px; }',
    '.pdf-frames .pdf-frames-extra img { width: 30mm; }',
    '.pdf-frames figcaption { font-size: 7pt; color: #5b6478; text-transform: uppercase; letter-spacing: .04em; }',
    '.pdf-noframe { width: 62mm; aspect-ratio: 16 / 9; border: 1px dashed #c9d0de; border-radius: 3px; display: flex; align-items: center; justify-content: center; font-size: 8pt; color: #8a92a6; }',
    '.pdf-shot-main { flex: 1; min-width: 0; }',
    '.pdf-shot-main h3 { margin: 0; font-size: 11pt; }',
    '.pdf-time { font: 9pt/1.3 ui-monospace, Menlo, Consolas, monospace; color: #3a4a6b; margin: 2px 0 4px; }',
    '.pdf-empty { color: #8a92a6; font-style: italic; }',
    '.pdf-gen-node { padding: 4px 0; border-bottom: 1px solid #eef0f5; break-inside: avoid; }',
    '.pdf-gen-node .name { font-weight: 600; }',
    '.pdf-gen-node pre { margin: 2px 0 0; white-space: pre-wrap; font-family: inherit; font-size: 8.5pt; line-height: 1.35; color: #38405a; }',
].join('\n');

function documentHtml(title, body) {
    return '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>' + esc(title) + '</title><style>' + CSS + '</style></head><body>' + body + '</body></html>';
}
function stat(value, label) {
    return '<div class="pdf-stat"><b>' + esc(value) + '</b><span>' + esc(label) + '</span></div>';
}
function head(kind, title, dateLabel, extra) {
    return '<header class="pdf-head"><h1>' + esc(kind + ' \u2013 ' + title) + '</h1><p>Exported ' + esc(dateLabel) + (extra ? ' \u00b7 ' + esc(extra) : '') + '</p></header>';
}

// Website boards: the sitemap as the board shows it (same model), grouped by lane and indented by URL hierarchy.
export function buildSitemapPdf({ title, dateLabel, model }) {
    const nodes = (model && model.nodes ? model.nodes : []).filter((n) => n.lane !== 'guidance');
    const edges = model && model.edges ? model.edges : [];
    const byKey = new Map(nodes.map((n) => [n.key, n]));
    const parentOf = new Map();
    for (const e of edges) if (e.kind === 'parent' && byKey.has(e.from) && byKey.has(e.to) && !parentOf.has(e.to)) parentOf.set(e.to, e.from);
    const depthOf = (node) => { let d = 0; let at = node.key; const seen = new Set(); while (parentOf.has(at) && !seen.has(at) && d < 6) { seen.add(at); at = parentOf.get(at); d += 1; } return d; };
    const linksOf = new Map();
    for (const e of edges) {
        if (e.kind === 'parent' || e.chrome || !byKey.has(e.from) || !byKey.has(e.to)) continue;
        const list = linksOf.get(e.from) || [];
        const target = byKey.get(e.to).label;
        if (!list.includes(target)) list.push(target);
        linksOf.set(e.from, list);
    }
    const pages = nodes.filter((n) => n.kind !== 'endpoint');
    const endpoints = nodes.length - pages.length;
    const signedIn = pages.filter((n) => n.access && n.access !== 'public').length;
    const lanes = LANE_ORDER.map((id) => ({ id, nodes: nodes.filter((n) => n.lane === id) })).filter((lane) => lane.nodes.length);
    const rank = (n) => String(n.route || n.label || '');
    let body = head('Sitemap', title, dateLabel, pages.length + ' pages');
    body += '<div class="pdf-stats">' + stat(pages.length, 'Pages') + stat(endpoints, 'API / endpoints') + stat(signedIn, 'Behind sign-in') + stat(model && model.outlined != null ? model.outlined : 0, 'Outlined') + stat(lanes.length, 'Sections') + '</div>';
    if (!nodes.length) body += '<p class="pdf-empty">This board has no pages yet.</p>';
    for (const lane of lanes) {
        body += '<h2>' + esc(LANE_LABELS[lane.id]) + '<small>' + lane.nodes.length + '</small></h2>';
        for (const node of [...lane.nodes].sort((a, b) => rank(a).localeCompare(rank(b)))) {
            const links = (linksOf.get(node.key) || []).slice(0, 8);
            body += '<div class="pdf-row" style="padding-left:' + depthOf(node) * 14 + 'px">'
                + '<span class="name">' + esc(node.label || 'Untitled') + '</span>'
                + (node.route ? '<span class="route">' + esc(node.route) + '</span>' : '')
                + '<span class="pdf-badge">' + esc(node.kind === 'endpoint' ? 'Endpoint' : 'Page') + '</span>'
                + (node.access && node.access !== 'public' ? '<span class="pdf-badge">' + esc(node.access) + '</span>' : '')
                + (node.method ? '<span class="pdf-badge">' + esc(node.method) + '</span>' : '')
                + (node.note ? '<div class="pdf-note">' + esc(clip(node.note, 600)) + '</div>' : '')
                + (links.length ? '<div class="pdf-links">Links to: ' + links.map(esc).join(', ') + '</div>' : '')
                + '</div>';
        }
    }
    return documentHtml('Sitemap \u2013 ' + title, body);
}

// Video boards: every shot in order with frames, timing and direction notes, then a summary of each generative board.
export function buildStoryboardPdf({ title, dateLabel, boards, generative }) {
    const shotBoards = boards || [];
    const shotCount = shotBoards.reduce((sum, b) => sum + b.shots.length, 0);
    const main = shotBoards.find((b) => b.main) || shotBoards[0] || null;
    const total = main && main.duration != null ? main.duration : shotBoards.reduce((max, b) => b.shots.reduce((m, s) => Math.max(m, Number(s.end_s) || 0), max), 0);
    let body = head('Storyboard', title, dateLabel, shotCount + ' shots \u00b7 ' + fmtPdfSeconds(total) + 's');
    body += '<div class="pdf-stats">' + stat(shotCount, 'Shots') + stat(fmtPdfSeconds(total) + 's', 'Duration') + stat(shotBoards.length, 'Shot boards') + stat((generative || []).length, 'Generative boards') + '</div>';
    if (!shotCount) body += '<p class="pdf-empty">This plan has no shots yet.</p>';
    for (const board of shotBoards) {
        if (!board.shots.length) continue;
        body += '<h2>' + esc(board.title) + '<small>' + board.shots.length + ' shots' + (board.duration != null ? ' \u00b7 ' + fmtPdfSeconds(board.duration) + 's' : '') + '</small></h2>';
        board.shots.forEach((shot, i) => {
            const primary = (shot.frames || []).find((f) => f.label === 'Start');
            const extra = (shot.frames || []).filter((f) => f !== primary);
            body += '<div class="pdf-shot"><div class="pdf-frames">'
                + (primary ? '<figure><img alt="Shot ' + (i + 1) + ' frame" src="' + esc(primary.src) + '"><figcaption>Start</figcaption></figure>' : '<div class="pdf-noframe">No frame yet</div>')
                + (extra.length ? '<div class="pdf-frames-extra">' + extra.map((f) => '<figure><img alt="' + esc(f.label) + ' frame" src="' + esc(f.src) + '"><figcaption>' + esc(f.label) + '</figcaption></figure>').join('') + '</div>' : '')
                + '</div><div class="pdf-shot-main"><h3>' + (i + 1) + '. ' + esc(shot.caption || 'Shot ' + (i + 1)) + '</h3>'
                + '<div class="pdf-time">' + fmtPdfSeconds(shot.start_s) + 's \u2013 ' + fmtPdfSeconds(shot.end_s) + 's (' + fmtPdfSeconds(Math.max(0, Number(shot.end_s) - Number(shot.start_s))) + 's)</div>'
                + (shot.note ? '<div class="pdf-note">' + esc(clip(shot.note, 1200)) + '</div>' : '<div class="pdf-note pdf-empty">No direction notes.</div>')
                + '</div></div>';
        });
    }
    for (const gen of generative || []) {
        body += '<h2>Generative board: ' + esc(gen.title) + '<small>' + gen.nodes.length + ' nodes \u00b7 ' + gen.wires + ' wires</small></h2>';
        for (const node of gen.nodes) {
            body += '<div class="pdf-gen-node"><span class="name">' + esc(node.label) + '</span>' + (node.model ? '<span class="pdf-badge">' + esc(node.model) + '</span>' : '')
                + (node.text ? '<pre>' + esc(clip(node.text, 700)) + '</pre>' : '') + '</div>';
        }
    }
    return documentHtml('Storyboard \u2013 ' + title, body);
}

// Prints the document from a hidden iframe. window.__planPdfExport exposes the exact HTML that was printed.
export function printPlanPdf(html, meta) {
    document.getElementById('plan-print-frame')?.remove();
    const frame = document.createElement('iframe');
    frame.id = 'plan-print-frame';
    frame.title = 'Print preview';
    frame.setAttribute('aria-hidden', 'true');
    frame.tabIndex = -1;
    frame.style.cssText = 'position:fixed;right:0;bottom:0;width:0;height:0;border:0;opacity:0;pointer-events:none';
    document.body.append(frame);
    const record = { ...(meta || {}), html, printed: false };
    window.__planPdfExport = record;
    return new Promise((resolve) => {
        frame.addEventListener('load', async () => {
            const images = [...frame.contentDocument.images];
            await Promise.all(images.map((img) => (img.complete ? null : new Promise((done) => { img.onload = done; img.onerror = done; }))));
            try { frame.contentWindow.focus(); frame.contentWindow.print(); } finally { record.printed = true; resolve(record); }
        }, { once: true });
        frame.srcdoc = html;
    });
}
