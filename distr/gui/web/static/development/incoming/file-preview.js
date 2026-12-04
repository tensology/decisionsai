import {
    attachmentFileKind,
    fileTypeIconSvg,
    isAudioAttachment,
    isImageAttachment,
} from './attachments.js';

export function createFilePreviewController({ actions }) {
    const mediaTranscriptions = new Map();

    function closeFilePreview() {
        const overlay = document.getElementById('incoming-file-preview-modal');
        if (!overlay) return;
        overlay.querySelectorAll('audio, video').forEach(player => {
            player.pause();
            player.removeAttribute('src');
            player.load();
        });
        overlay.remove();
        if (overlay._releaseFileUrl) overlay._releaseFileUrl();
        document.body.style.overflow = overlay._previousOverflow || '';
        document.removeEventListener('keydown', onFilePreviewKey, true);
        if (overlay._returnFocus?.isConnected) overlay._returnFocus.focus({ preventScroll: true });
    }

    function onFilePreviewKey(event) {
        const overlay = document.getElementById('incoming-file-preview-modal');
        if (!overlay) return;
        if (event.key === 'Escape') {
            event.preventDefault();
            event.stopImmediatePropagation();
            closeFilePreview();
        }
        if (event.key === 'Tab') {
            const nodes = [...overlay.querySelectorAll('button, a[href], audio, video, iframe, [tabindex="0"]')]
                .filter(node => !node.hidden && !node.disabled && node.getClientRects().length);
            const first = nodes[0], last = nodes[nodes.length - 1];
            if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
            else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
        }
    }

    function openFilePreview(meta) {
        if (!meta?.url) return;
        const returnFocus = document.activeElement;
        closeFilePreview();
        const mime = String(meta.mime_type || '').toLowerCase();
        const filename = meta.filename || meta.name || 'Attachment';
        const name = meta.display_name || meta.name || 'Attachment';
        let body, playable = false, isPdf = false;
        if (mime.startsWith('image/') || /\.(png|jpe?g|gif|webp|avif)$/i.test(filename) || isImageAttachment({ mime_type: mime, name: filename })) {
            body = `<img class="file-preview-image" src="${actions.escapeHtml(meta.url)}" alt="${actions.escapeHtml(filename)}">`;
        } else if (mime.startsWith('audio/') || isAudioAttachment({ mime_type: mime, name: filename, kind: meta.kind })) {
            playable = true;
            body = `<audio class="file-preview-audio" controls autoplay preload="metadata" src="${actions.escapeHtml(meta.url)}"></audio>`;
        } else if (mime.startsWith('video/') || /\.(mp4|webm|mov|3gp)$/i.test(filename)) {
            playable = true;
            body = `<video class="file-preview-image" controls autoplay playsinline preload="metadata" src="${actions.escapeHtml(meta.url)}"></video>`;
        } else if (mime === 'application/pdf' || /\.pdf$/i.test(filename)) {
            // 2026-11-11: the embedded PDF viewer has its own download, so no footer button or generic "PDF" title.
            isPdf = true;
            body = `<iframe class="file-preview-frame" title="${actions.escapeHtml(filename)}" src="${actions.escapeHtml(meta.url)}"></iframe>`;
        } else if (mime.startsWith('text/') || mime === 'application/json' || /\.(txt|md|csv|json|log)$/i.test(filename)) {
            body = '<pre class="file-preview-text" data-file-preview-text>Loading...</pre>';
        } else {
            body = '<p class="file-preview-other">Preview is not available for this file type. Download the original to open it.</p>';
        }
        const overlay = document.createElement('div');
        overlay.className = 'proposal-modal-overlay file-preview-overlay';
        overlay.id = 'incoming-file-preview-modal';
        overlay._previousOverflow = document.body.style.overflow;
        overlay._returnFocus = returnFocus;
        overlay._releaseFileUrl = meta.releaseUrl;
        // Title: file-type icon plus the complete file name (wraps, never truncated).
        const titleIcon = fileTypeIconSvg(attachmentFileKind({ mime_type: mime, filename }), 24);
        overlay.innerHTML = `<div class="proposal-modal file-preview-modal${playable ? ' has-transcript' : ''}" role="dialog" aria-modal="true" aria-label="${actions.escapeHtml(name)}">
            <header><div class="proposal-modal-title"><h3 class="file-preview-title" title="${actions.escapeHtml(filename)}">${titleIcon}<span class="file-preview-title-name">${actions.escapeHtml(filename)}</span></h3>${meta.caption ? `<p class="proposal-modal-desc">${actions.escapeHtml(meta.caption)}</p>` : ''}</div><button type="button" class="proposal-modal-close" aria-label="Close" data-file-preview-close>×</button></header>
            <div class="proposal-modal-body file-preview-body">${body}
                <p class="file-preview-error hidden" data-media-error role="alert">This media could not be played. Download the original to open it in another player.</p>
                ${playable ? '<section class="file-preview-transcript" aria-label="Transcript"><h4>Transcript</h4><div data-media-transcript role="status" aria-live="polite"></div><button class="proposal-btn ghost hidden" type="button" data-transcript-retry>Retry transcription</button></section>' : ''}
            </div>
            ${isPdf ? '' : `<footer><a class="proposal-btn ghost" href="${actions.escapeHtml(meta.url)}" download="${actions.escapeHtml(filename)}">Download</a></footer>`}
        </div>`;
        document.body.style.overflow = 'hidden';
        document.body.appendChild(overlay);
        overlay.addEventListener('click', event => { if (event.target === overlay) closeFilePreview(); });
        overlay.querySelector('[data-file-preview-close]').addEventListener('click', closeFilePreview);
        document.addEventListener('keydown', onFilePreviewKey, true);
        overlay.querySelector('[data-file-preview-close]').focus({ preventScroll: true });
        const player = overlay.querySelector('audio, video');
        overlay.querySelector('img')?.addEventListener('error', () => { const notice = overlay.querySelector('[data-media-error]'); notice.textContent = 'The image could not be loaded. Download the original to open it.'; notice.classList.remove('hidden'); });
        player?.addEventListener('error', () => overlay.querySelector('[data-media-error]').classList.remove('hidden'));
        if (player) player.play().catch(() => { /* Native controls remain available if autoplay is blocked. */ });
        const transcriptNode = overlay.querySelector('[data-media-transcript]');
        const retry = overlay.querySelector('[data-transcript-retry]');
        const showTranscript = data => {
            if (!overlay.isConnected) return;
            transcriptNode.textContent = data.transcript || 'No speech detected.';
            retry.classList.add('hidden');
        };
        const generateTranscript = async () => {
            transcriptNode.textContent = 'Transcribing...';
            retry.classList.add('hidden');
            try {
                if (!mediaTranscriptions.has(meta.url)) {
                    mediaTranscriptions.set(meta.url, actions.api(meta.transcription_url.replace(/^\/api/, ''), { method: 'POST', body: {} })
                        .catch(error => { mediaTranscriptions.delete(meta.url); throw error; }));
                }
                const data = await mediaTranscriptions.get(meta.url);
                document.querySelectorAll('[data-thread-file-preview]').forEach(button => {
                    const item = JSON.parse(button.dataset.threadFilePreview);
                    if (item.url !== meta.url) return;
                    Object.assign(item, { transcript: data.transcript, transcript_status: data.status });
                    button.dataset.threadFilePreview = JSON.stringify(item);
                    const tip = `${item.name}\n\nTranscript:\n${data.transcript || 'No speech detected.'}`;
                    button.title = tip;
                    button.dataset.tooltip = tip;
                });
                showTranscript(data);
            } catch (_) {
                if (!overlay.isConnected) return;
                transcriptNode.textContent = 'Transcription could not be completed.';
                retry.classList.remove('hidden');
            }
        };
        if (playable) {
            if (meta.transcript || meta.transcript_status === 'empty') showTranscript(meta);
            else if (meta.transcription_url) generateTranscript();
            else transcriptNode.textContent = 'No transcript available.';
            retry.addEventListener('click', generateTranscript);
        }
        const textNode = overlay.querySelector('[data-file-preview-text]');
        if (textNode) fetch(meta.url).then(response => {
            if (!response.ok) {
                const url = new URL(meta.url, window.location.href);
                const linkedProposal = url.pathname.startsWith('/api/workflows/studio/incoming/proposals/files/')
                    && url.searchParams.has('review_key');
                if (linkedProposal && response.status === 404) {
                    overlay.querySelector('footer')?.classList.add('hidden');
                    textNode.setAttribute('role', 'status');
                    return 'This attachment is no longer available on the linked proposal. Reopen the proposal to check its files.';
                }
                return 'Could not load the file.';
            }
            return response.text();
        }).then(text => { textNode.textContent = text; })
            .catch(() => { textNode.textContent = 'Could not load the file.'; });
    }

    return { closeFilePreview, openFilePreview };
}
