export function parseCssPx(value) {
    const raw = String(value || '').trim();
    if (!raw) return NaN;
    const match = raw.match(/^(\d+(?:\.\d+)?)\s*px$/i) || raw.match(/^(\d+(?:\.\d+)?)$/);
    return match ? Number(match[1]) : NaN;
}

export function isDeclaredTrackingPixel(img) {
    const dims = [];
    for (const attr of ['width', 'height']) {
        const n = parseCssPx(img.getAttribute(attr));
        if (Number.isFinite(n)) dims.push(n);
    }
    const style = String(img.getAttribute('style') || '');
    for (const prop of ['width', 'height']) {
        const match = style.match(new RegExp(`(?:^|;)\\s*${prop}\\s*:\\s*([^;]+)`, 'i'));
        const n = match ? parseCssPx(match[1]) : NaN;
        if (Number.isFinite(n)) dims.push(n);
    }
    return dims.some((n) => n <= 3);
}

export function sanitizeEmailHtml(html) {
    const template = document.createElement('template');
    template.innerHTML = String(html || '');
    const blocked = new Set(['script', 'iframe', 'object', 'embed', 'link', 'meta', 'base', 'form']);
    const dropNodes = [];
    // 2026-11-12 nov11-audit-4: the preview frame inherits the app CSP (font-src/style-src 'self'), so
    // remote web fonts and remote @import sheets in email <style> blocks can never load there and only
    // log CSP errors. Drop just those rules; the text already falls back to the next font in the stack.
    const remoteUrl = /url\(\s*['"]?\s*(?:https?:)?\/\//i;
    template.content.querySelectorAll('style').forEach((style) => {
        const css = String(style.textContent || '');
        const cleaned = css
            .replace(/@font-face\s*\{[^}]*\}/gi, (rule) => (remoteUrl.test(rule) ? '' : rule))
            .replace(/@import\s+(?:url\(\s*)?['"]?\s*(?:https?:)?\/\/[^;]*;?/gi, '');
        if (cleaned !== css) style.textContent = cleaned;
    });
    template.content.querySelectorAll('*').forEach((node) => {
        const tag = node.tagName.toLowerCase();
        if (blocked.has(tag)) {
            node.remove();
            return;
        }
        if (tag === 'img' && isDeclaredTrackingPixel(node)) {
            dropNodes.push(node);
            return;
        }
        [...node.attributes].forEach((attr) => {
            const name = attr.name.toLowerCase();
            const value = String(attr.value || '');
            if (name.startsWith('on') || name === 'srcdoc') {
                node.removeAttribute(attr.name);
                return;
            }
            if ((name === 'href' || name === 'xlink:href') && /^\s*javascript:/i.test(value)) {
                node.removeAttribute(attr.name);
                return;
            }
            if (name === 'src' || name === 'poster' || name === 'background') {
                const remote = /^\s*https?:/i.test(value) || /^\s*\/\//.test(value);
                if (!remote) return;
                // Allow real remote <img src="https://...">; strip other remote media attrs.
                // Tracking pixels are removed by declared size (above) or natural size on load.
                if (tag === 'img' && name === 'src') return;
                node.removeAttribute(attr.name);
            }
        });
        if (tag === 'a') {
            node.setAttribute('target', '_blank');
            node.setAttribute('rel', 'noopener noreferrer');
        }
    });
    dropNodes.forEach((node) => node.remove());
    return template.innerHTML;
}

export function mailBodyHtml(item, escapeHtml) {
    const htmlBody = String(item.html_body || '').trim();
    const plain = String(item.text || item.snippet || '').trim() || 'No message text';
    if (htmlBody) {
        const cidMap = {};
        (item.attachments || []).forEach((attachment) => {
            const cid = String(attachment.content_id || attachment.cid || '').replace(/^<|>$/g, '');
            const url = attachment.preview_url || attachment.url || '';
            if (cid && url) cidMap[cid.toLowerCase()] = url;
        });
        let rewritten = htmlBody.replace(/cid:([^"'\s>]+)/gi, (_, raw) => {
            const key = String(raw || '').replace(/^<|>$/g, '').toLowerCase();
            return cidMap[key] || 'about:blank';
        });
        rewritten = sanitizeEmailHtml(rewritten);
        // Same app font as the rest of the UI (Quicksand); the iframe does not inherit it.
        const doc = `<!doctype html><html><head><meta charset="utf-8"><base target="_blank"><link rel="stylesheet" href="/static/vendor/quicksand.css"><style>
            html,body{margin:0;padding:0;background:#fff;color:#111827;}
            body{font:14px/1.55 Quicksand,sans-serif;word-break:break-word;}
            img{max-width:100%;height:auto;}
            a{color:#1d4ed8;}
            pre,code{white-space:pre-wrap;word-break:break-word;}
        </style></head><body>${rewritten}</body></html>`;
        return `<iframe class="incoming-mail-html-frame" title="Email body" sandbox="allow-same-origin allow-popups allow-popups-to-escape-sandbox" referrerpolicy="no-referrer" srcdoc="${escapeHtml(doc)}"></iframe>`;
    }
    return `<div class="incoming-gmail-body incoming-gmail-body-plain">${escapeHtml(plain)}</div>`;
}

export function mailMessageCardHtml(item, { escapeHtml, formatDateTime, incomingItemKey }) {
    const from = item.sender || 'Unknown sender';
    const when = formatDateTime(item.created_at);
    const to = item.recipient
        ? `<div class="incoming-mail-header-row"><span class="incoming-mail-header-label">To</span><span>${escapeHtml(item.recipient)}</span></div>`
        : '';
    return `<section class="incoming-gmail-message" data-incoming-msg="${escapeHtml(incomingItemKey(item))}" data-mail-key="${escapeHtml(item.key || '')}" data-mail-id="${escapeHtml(item.source_message_id || '')}" data-mail-sender="${escapeHtml(from)}" data-mail-subject="${escapeHtml(item.subject || '')}"><header class="incoming-mail-headers"><div class="incoming-mail-header-row"><span class="incoming-mail-header-label">From</span><strong>${escapeHtml(from)}</strong></div>${to}<div class="incoming-mail-header-row"><span class="incoming-mail-header-label">Date</span><time>${escapeHtml(when)}</time></div></header>${mailBodyHtml(item, escapeHtml)}</section>`;
}

export function mailReplySubject(conversation) {
    const label = String(conversation?.label || '').trim();
    if (!label) return 'Re:';
    return /^re:/i.test(label) ? label : `Re: ${label}`;
}

export function mailChannelFromReader(root) {
    if (root?.id === 'incoming-mailshot-reader' || root?.closest?.('#incoming-panel-mailshot')) return 'mailshot';
    return 'gmail';
}
