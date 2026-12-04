// 2026-11-11 attachment icons: one shared file-type icon for the Gmail/Mailshot attachment bar and the preview title.
const FILE_TYPE_STYLES = {
    pdf: ['PDF', '#e5484d'],
    word: ['DOC', '#2b6fd6'],
    sheet: ['XLS', '#1f9d55'],
    slides: ['PPT', '#e8702a'],
    image: ['IMG', '#8b5cf6'],
    audio: ['AUD', '#d946ef'],
    video: ['VID', '#0ea5e9'],
    archive: ['ZIP', '#b7791f'],
    code: ['CODE', '#0d9488'],
    text: ['TXT', '#64748b'],
    file: ['FILE', '#6b7280'],
};
const FILE_TYPE_EXTENSIONS = {
    word: ['doc', 'docx', 'docm', 'dot', 'dotx', 'odt', 'rtf', 'pages'],
    sheet: ['xls', 'xlsx', 'xlsm', 'xlsb', 'ods', 'csv', 'tsv', 'numbers'],
    slides: ['ppt', 'pptx', 'pptm', 'pps', 'ppsx', 'odp', 'key'],
    image: ['png', 'jpg', 'jpeg', 'gif', 'webp', 'avif', 'heic', 'heif', 'bmp', 'tif', 'tiff', 'svg', 'ico'],
    audio: ['mp3', 'm4a', 'wav', 'ogg', 'oga', 'opus', 'aac', 'flac', 'amr', 'weba'],
    video: ['mp4', 'm4v', 'mov', 'webm', 'mkv', 'avi', '3gp', 'wmv'],
    archive: ['zip', '7z', 'rar', 'tar', 'gz', 'tgz', 'bz2', 'xz', 'zst'],
    code: ['js', 'mjs', 'ts', 'tsx', 'jsx', 'py', 'rb', 'php', 'java', 'kt', 'swift', 'go', 'rs', 'c', 'h', 'cpp', 'cs', 'sh', 'sql', 'html', 'htm', 'css', 'xml', 'json', 'yaml', 'yml', 'toml', 'ini'],
    text: ['txt', 'md', 'log', 'eml', 'vcf', 'ics'],
};

export function attachmentFileKind(item) {
    const mime = String(item?.mime_type || item?.type || '').toLowerCase().split(';', 1)[0].trim();
    const name = String(item?.filename || item?.name || '').toLowerCase().trim();
    const ext = (name.match(/\.([a-z0-9]+)$/) || ['', ''])[1];
    const byExt = (kind) => FILE_TYPE_EXTENSIONS[kind].includes(ext);
    if (mime === 'application/pdf' || ext === 'pdf') return 'pdf';
    if (/msword|wordprocessingml|opendocument\.text|\/rtf$/.test(mime) || byExt('word')) return 'word';
    if (/ms-excel|spreadsheetml|opendocument\.spreadsheet|^text\/(csv|tab-separated-values)$/.test(mime) || byExt('sheet')) return 'sheet';
    if (/ms-powerpoint|presentationml|opendocument\.presentation/.test(mime) || byExt('slides')) return 'slides';
    if (mime.startsWith('image/') || byExt('image')) return 'image';
    if (mime.startsWith('audio/') || byExt('audio')) return 'audio';
    if (mime.startsWith('video/') || byExt('video')) return 'video';
    if (/zip|x-7z|x-rar|vnd\.rar|x-tar|gzip|x-bzip|x-xz/.test(mime) || byExt('archive')) return 'archive';
    if (/javascript|json|xml|x-python|x-sh|typescript|^text\/(html|css|x-)/.test(mime) || byExt('code')) return 'code';
    if (mime.startsWith('text/') || byExt('text')) return 'text';
    return 'file';
}

export function fileTypeIconSvg(kind, size = 28) {
    const key = Object.prototype.hasOwnProperty.call(FILE_TYPE_STYLES, kind) ? kind : 'file';
    const [label, color] = FILE_TYPE_STYLES[key];
    const height = Number(size) || 28;
    const width = Math.round(height * 24 / 28);
    return `<svg class="file-type-icon file-type-${key}" data-file-kind="${key}" width="${width}" height="${height}" viewBox="0 0 24 28" aria-hidden="true" focusable="false">`
        + '<path d="M3.5 1h11.5l6.5 6.5V25.5a1.5 1.5 0 0 1-1.5 1.5h-16.5A1.5 1.5 0 0 1 2 25.5v-23A1.5 1.5 0 0 1 3.5 1z" fill="#f8fafc" stroke="#cbd5e1"/>'
        + '<path d="M15 1v5a1.5 1.5 0 0 0 1.5 1.5h5" fill="#e2e8f0" stroke="#cbd5e1"/>'
        + `<rect x="0.5" y="14.5" width="20" height="8.5" rx="1.75" fill="${color}"/>`
        + `<text x="10.5" y="20.6" text-anchor="middle" font-family="Quicksand, system-ui, sans-serif" font-size="${label.length > 3 ? 5.2 : 6}" font-weight="700" fill="#fff">${label}</text></svg>`;
}

export function collectConversationMailAttachments(conversation) {
    const seen = new Set();
    const out = [];
    for (const message of (conversation?.messages || [])) {
        for (const attachment of (message.attachments || [])) {
            if (!attachment || typeof attachment !== 'object') continue;
            const key = [
                attachment.attachment_id || '',
                attachment.content_id || '',
                attachment.filename || attachment.name || '',
                message.source_message_id || message.id || '',
            ].join('|');
            if (seen.has(key)) continue;
            seen.add(key);
            out.push({
                ...attachment,
                message_id: attachment.message_id || message.source_message_id || '',
                preview_url: attachment.preview_url || '',
            });
        }
    }
    return out;
}

export function mailAttachmentPreviewUrl(attachment) {
    if (attachment?.preview_url) return String(attachment.preview_url);
    const mid = String(attachment?.message_id || '').trim();
    const aid = String(attachment?.attachment_id || '').trim();
    const cid = String(attachment?.content_id || '').replace(/^<|>$/g, '').trim();
    if (!mid || (!aid && !cid)) return '';
    const params = new URLSearchParams({ message_id: mid });
    if (aid) params.set('attachment_id', aid);
    if (cid) params.set('content_id', cid);
    const provider = String(attachment?.provider || '').trim().toLowerCase();
    if (provider) params.set('provider', provider);
    else if (mid.startsWith('email-')) params.set('provider', 'mailshot');
    return `/api/workflows/studio/incoming/mail/attachment?${params.toString()}`;
}

export function formatAttachmentBytes(value) {
    const size = Number(value) || 0;
    if (size <= 0) return '';
    if (size < 1024) return `${size} B`;
    if (size < 1024 * 1024) return `${(size / 1024).toFixed(size < 10 * 1024 ? 1 : 0)} KB`;
    return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

export function formatAttachmentDuration(seconds) {
    const total = Math.round(Number(seconds) || 0);
    if (!total || total < 0) return '';
    const mins = Math.floor(total / 60);
    const secs = total % 60;
    return mins > 0 ? `${mins}:${String(secs).padStart(2, '0')}` : `${secs}s`;
}

export function attachmentMimeBase(value) {
    return String(value || '').split(';', 1)[0].trim().toLowerCase();
}

export function isAudioAttachment(item) {
    const mime = attachmentMimeBase(item?.mime_type);
    const kind = String(item?.kind || '').toLowerCase();
    const name = String(item?.name || '');
    return mime.startsWith('audio/') || ['audio', 'voice', 'ptt'].includes(kind) || /\.(oga|ogg|opus|mp3|m4a|wav|aac)$/i.test(name);
}

export function isImageAttachment(item) {
    const mime = attachmentMimeBase(item?.mime_type);
    const kind = String(item?.kind || '').toLowerCase();
    return mime.startsWith('image/') || ['image', 'photo', 'sticker'].includes(kind);
}

export function proposalAttachmentLabel(item) {
    const kind = String(item?.kind || '').toLowerCase();
    const mime = attachmentMimeBase(item?.mime_type);
    const name = String(item?.name || '').trim();
    if (['voice', 'ptt'].includes(kind) || (mime.startsWith('audio/') && /voice|ptt|whatsapp_voice/i.test(name))) return 'Voice note';
    if (mime.startsWith('audio/') || kind === 'audio') return 'Audio';
    if (isImageAttachment(item)) return 'Image';
    if (mime === 'application/pdf' || /\.pdf$/i.test(name)) return 'PDF';
    if (name) {
        const base = name.replace(/^whatsapp[_-]/i, '').replace(/[_-]+/g, ' ').replace(/\.[a-z0-9]+$/i, '');
        if (base && base.length <= 48) return base.replace(/\b\w/g, (ch) => ch.toUpperCase());
    }
    return name || 'Attachment';
}

export function proposalAttachmentMetaLine(item) {
    const parts = [];
    const duration = formatAttachmentDuration(item?.duration ?? item?.media_duration);
    const size = formatAttachmentBytes(item?.size);
    if (duration) parts.push(duration);
    if (size) parts.push(size);
    const mime = attachmentMimeBase(item?.mime_type);
    if (mime && !mime.startsWith('audio/')) parts.push(mime);
    else if (mime.startsWith('audio/') && !duration) parts.push(mime.split('/')[1] || 'audio');
    return parts.join(' · ');
}

export function normalizeProposalTask(item, index) {
    if (item && typeof item === 'object' && !Array.isArray(item)) {
        const title = String(item.title || item.name || item.task || item.summary || '').trim();
        const description = String(item.description || item.details || item.detail || item.body || '').trim();
        const acceptance = item.acceptance_criteria || item.acceptance || item.done_when || item.criteria || '';
        const acceptanceText = Array.isArray(acceptance)
            ? acceptance.map((row) => String(row || '').trim()).filter(Boolean).join('\n')
            : String(acceptance || '').trim();
        const status = String(item.status || item.state || '').trim() || 'To do';
        const estimate = item.estimate || item.estimated_minutes || item.minutes || '';
        return {
            number: index + 1,
            title: title || `Task ${index + 1}`,
            description,
            acceptance: acceptanceText,
            status,
            estimate: estimate === '' || estimate == null ? '' : String(estimate),
            rich: Boolean(title || description || acceptanceText || item.status),
        };
    }
    const title = String(item || '').trim();
    return {
        number: index + 1,
        title: title || `Task ${index + 1}`,
        description: '',
        acceptance: '',
        status: 'To do',
        estimate: '',
        rich: false,
    };
}

export function stripTranscriptionPrefix(text) {
    return String(text || '').replace(/^\[(?:Transcription|Transcript)\]\s*/i, '').trim();
}

export function loadProposalTaskDone(proposal) {
    const indexes = proposal?.task_completed_indexes;
    return new Set(Array.isArray(indexes) ? indexes.filter((n) => Number.isInteger(n) && n >= 0 && n < (proposal.tasks || []).length) : []);
}

export function mailAttachmentBarHtml(conversation, escapeHtml) {
    const attachments = collectConversationMailAttachments(conversation);
    if (!attachments.length) return '';
    const items = attachments.map((attachment) => {
        const name = String(attachment.filename || attachment.name || 'Attachment');
        const mime = String(attachment.mime_type || attachment.type || '');
        const url = mailAttachmentPreviewUrl(attachment);
        const label = proposalAttachmentLabel({ name, mime_type: mime, kind: attachment.kind || '' });
        const isImage = mime.toLowerCase().startsWith('image/') || /\.(png|jpe?g|gif|webp)$/i.test(name);
        const payload = escapeHtml(JSON.stringify({
            url,
            name: label,
            filename: name,
            mime_type: mime,
            caption: '',
        }));
        const thumb = (url && isImage)
            ? `<img class="incoming-mail-attach-thumb" src="${escapeHtml(url)}" alt="" loading="lazy">`
            : `<span class="incoming-mail-attach-icon" aria-hidden="true">${fileTypeIconSvg(attachmentFileKind({ mime_type: mime, filename: name }))}</span>`;
        const disabled = url ? '' : ' disabled';
        return `<button type="button" class="incoming-mail-attach-chip"${disabled} data-file-preview="${payload}" title="${escapeHtml(name)}">${thumb}<span class="incoming-mail-attach-name">${escapeHtml(name)}</span></button>`;
    }).join('');
    // Up to three rows of full-name chips; more columns scroll horizontally.
    return `<div class="incoming-mail-attachment-bar" aria-label="Attachments"><div class="incoming-mail-attachment-bar-track" style="--attach-rows:${Math.min(attachments.length, 3)}">${items}</div></div>`;
}
