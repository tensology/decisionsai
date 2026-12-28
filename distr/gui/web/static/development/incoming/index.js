import {
    compareIncomingMessagesNewestFirst,
    incomingConversationLabel,
    proposalSourceStartTime,
    compareIncomingProposalsNewestFirst,
} from './sorting.js';
import {
    attachmentFileKind,
    fileTypeIconSvg,
    formatAttachmentBytes,
    formatAttachmentDuration,
    attachmentMimeBase,
    isAudioAttachment,
    isImageAttachment,
    proposalAttachmentLabel,
    proposalAttachmentMetaLine,
    normalizeProposalTask,
    stripTranscriptionPrefix,
    loadProposalTaskDone,
    mailAttachmentBarHtml as renderMailAttachmentBarHtml,
} from './attachments.js';
import {
    mailMessageCardHtml as renderMailMessageCardHtml,
    mailReplySubject,
    mailChannelFromReader,
} from './email-sanitize.js';
import { createFilePreviewController } from './file-preview.js';
import { createDismissedController } from './dismissed.js';
import { createProactiveSuggestions } from './proactive.js?v=20261228-incoming-r4';
import { patchChildren } from '../shell/dom-patch.js?v=20261228-incoming-r1';
import { recordRender } from '../shell/render-metrics.js?v=20261224-perf-r3';

export {
    compareIncomingMessagesNewestFirst,
    incomingConversationLabel,
    proposalSourceStartTime,
    compareIncomingProposalsNewestFirst,
    attachmentFileKind,
    fileTypeIconSvg,
};

const QUICK_REPLY_PATH = '/workflows/studio/incoming/mail/reply';
const QUICK_REPLY_UNKNOWN = 'Send was not confirmed. Check the original conversation before sending again.';
const quickReplyStorageKey = key => `decisions.incoming.quick-reply.v1:${key}`;

// Owns incoming rendering, interactions, and private view state.
export function createIncoming({ context, actions, el, shared: { fileDropZoneHtml, proposalThreadToast } }) {
    let dismissExpiredBusy = false;
    const proposalMutations = new Set();
    const proposalSpokenText = new Map();
    const quickReplyDrafts = new Map();
    const whatsappReaders = new Map();
    const incomingSourceDrafts = new Map();
    const incomingSourceDraftLoads = new Map();
    const incomingDraftTrust = new Map();
    const incomingDraftTrustLoads = new Set();
    let proposalReadRequest = null;
    let incomingOperation = '';
    let manualCheckBusy = false;
    let checkStatusTimer = null;
    let checkStatusGeneration = 0;
    let incomingChecks = null;
    let incomingCheckError = '';
    const proactive = createProactiveSuggestions({
        actions,
        el,
        onChange: () => {
            if (context.workspaceMode === 'incoming') renderIncomingWorkspace();
        },
    });

    function checksAreRunning() {
        return Object.values(incomingChecks || {}).some(row => ['queued', 'running'].includes(row.source_state)
            || ['queued', 'running'].includes(row.recalibration?.state));
    }

    function renderCheckStatus() {
        const node = el('incoming-check-status');
        if (!node) return;
        const rows = Object.values(incomingChecks || {});
        const failed = rows.some(row => row.source_state === 'failed' || ['failed', 'partial'].includes(row.recalibration?.state));
        const checking = checksAreRunning();
        const updated = rows.reduce((sum, row) => sum + Number(row.recalibration?.updated || 0), 0);
        node.classList.toggle('hidden', !incomingChecks && !incomingCheckError);
        node.classList.toggle('error', Boolean(incomingCheckError) || failed);
        node.textContent = incomingCheckError || (checking ? 'Checking sources and proposal project assignments in the background...'
            : failed ? 'Incoming check incomplete. Some sources or proposals could not be checked. Try Check incoming again.'
            : `Incoming checked. ${updated} proposal${updated === 1 ? '' : 's'} updated.`);
    }

    function watchIncomingCheck(generation, remaining = 240) {
        if (checkStatusTimer) clearTimeout(checkStatusTimer);
        checkStatusTimer = setTimeout(async () => {
            checkStatusTimer = null;
            if (generation !== checkStatusGeneration || context.workspaceMode !== 'incoming' || !remaining) return;
            if (document.hidden) { watchIncomingCheck(generation, remaining - 1); return; }
            try {
                const result = await actions.api('/workflows/studio/incoming/check');
                if (generation !== checkStatusGeneration) return;
                incomingChecks = result.checks || null;
                incomingCheckError = '';
                renderCheckStatus();
                if (checksAreRunning()) watchIncomingCheck(generation, remaining - 1);
                else await refreshIncomingData({ force: true });
            } catch (error) {
                incomingCheckError = error.data?.error || 'Could not check background progress. Try Check incoming again.';
                renderCheckStatus();
            }
        }, 5000);
    }

    async function checkIncoming() {
        if (manualCheckBusy || incomingOperation) return;
        manualCheckBusy = true;
        const generation = ++checkStatusGeneration;
        setResyncBusy(true);
        incomingCheckError = '';
        try {
            const [checkRes] = await Promise.allSettled([
                actions.api('/workflows/studio/incoming/check', { method: 'POST', body: {} }),
                actions.api('/tickets/whatsapp/sync', { method: 'POST' }),
                proactive.scanNow(),
            ]);
            if (checkRes.status === 'fulfilled') {
                const result = checkRes.value;
                if (result?.success === false) throw new Error(result.error || 'Incoming checking could not be started.');
                incomingChecks = result.checks || null;
            } else {
                throw checkRes.reason;
            }
            await refreshIncomingData({ force: true });
            if (checksAreRunning()) watchIncomingCheck(generation);
        } catch (error) {
            incomingCheckError = error?.data?.error || error?.message || 'Incoming checking could not be started.';
            await refreshIncomingData({ force: true });
        } finally {
            manualCheckBusy = false;
            setResyncBusy(false);
            renderCheckStatus();
        }
    }
    const state = {
        incoming: [],
        incomingLinks: [],
        incomingChannels: {},
        incomingProposals: [],
        incomingPendingMerges: [],
        incomingProposalsError: '',
        incomingProposalSync: null,
        incomingError: '',
        incomingLoad: null,
        incomingLoadedAt: 0,
        incomingFilter: 'proposals',
        incomingMobileDetail: false,
        selectedIncomingConversationKey: '',
        incomingLinkConversationKey: '',
        selectedGmailThreadKey: '',
        selectedMailshotThreadKey: '',
        incomingWhatsAppLimit: 80,
        incomingGmailLimit: 80,
        incomingMailshotLimit: 80,
    };
    const INCOMING_FILTERS = new Set(['proposals', 'proactive', 'whatsapp', 'gmail', 'mailshot']);

    function incomingSelectedKeyForFilter(filter = state.incomingFilter) {
        if (filter === 'whatsapp') return state.selectedIncomingConversationKey || '';
        if (filter === 'gmail') return state.selectedGmailThreadKey || '';
        if (filter === 'mailshot') return state.selectedMailshotThreadKey || '';
        return '';
    }

    function incomingLocationPath() {
        const params = new URLSearchParams();
        const currentParams = new URLSearchParams(window.location.search);
        const proposalKey = currentParams.get('proposal_key');
        if (proposalKey && state.incomingFilter === 'proposals') params.set('proposal_key', proposalKey);
        if (INCOMING_FILTERS.has(state.incomingFilter) && state.incomingFilter !== 'proposals') {
            params.set('folder', state.incomingFilter);
        }
        const selectedKey = incomingSelectedKeyForFilter();
        if (selectedKey) params.set('conversation', selectedKey);
        const search = params.toString();
        return `/development/incoming/${search ? `?${search}` : ''}`;
    }

    function syncIncomingUrl({ replace = false } = {}) {
        if (context.embeddedProposalReview || typeof window === 'undefined') return;
        const path = incomingLocationPath();
        const current = window.location.pathname + window.location.search;
        if (current === path) return;
        if (actions.setLocation) actions.setLocation(path, { replace });
        else window.history[replace ? 'replaceState' : 'pushState']({}, '', path);
    }

    function readIncomingUrlState() {
        if (context.embeddedProposalReview || typeof window === 'undefined') return;
        const params = new URLSearchParams(window.location.search);
        const folder = params.get('folder') || params.get('filter') || '';
        if (INCOMING_FILTERS.has(folder)) state.incomingFilter = folder;
        const conversation = params.get('conversation') || params.get('thread') || '';
        if (!conversation) return;
        const source = conversation.split(':')[0];
        if (source === 'whatsapp') {
            state.selectedIncomingConversationKey = conversation;
            state.incomingMobileDetail = true;
            if (!INCOMING_FILTERS.has(folder)) state.incomingFilter = 'whatsapp';
        } else if (source === 'gmail') {
            state.selectedGmailThreadKey = conversation;
            state.incomingMobileDetail = true;
            if (!INCOMING_FILTERS.has(folder)) state.incomingFilter = 'gmail';
        } else if (source === 'mailshot') {
            state.selectedMailshotThreadKey = conversation;
            state.incomingMobileDetail = true;
            if (!INCOMING_FILTERS.has(folder)) state.incomingFilter = 'mailshot';
        }
    }
    if (!context.embeddedProposalReview) readIncomingUrlState();
    function incomingBoardOptions(selectedId) {
        const localBoards = context.boards.filter((board) => board.provider === 'decisions');
        return (
            '<option value="">Choose board</option>' +
            localBoards
                .map(
                    (board) =>
                        `<option value="${Number(board.local_id || board.id)}"${Number(selectedId) === Number(board.local_id || board.id) ? ' selected' : ''}>${actions.escapeHtml(board.name || 'Board')}</option>`
                )
                .join('')
        );
    }

    function incomingConversations(sourceFilter = state.incomingFilter) {
        const grouped = new Map();
        state.incoming.forEach((item) => {
            const source = String(item.source || 'unknown').toLowerCase();
            if (!['whatsapp', 'gmail', 'mailshot', 'telegram'].includes(source)) return;
            const threadId = String(item.source_thread_id || item.sender || item.key || 'unknown');
            const key = `${source}:${threadId}`;
            if (!grouped.has(key)) grouped.set(key, { key, source, threadId, messages: [] });
            grouped.get(key).messages.push(item);
        });
        if (!sourceFilter || sourceFilter === 'whatsapp') {
            state.incomingLinks
                .filter((link) => link.source === 'whatsapp')
                .forEach((link) => {
                    const threadId = String(link.source_thread_id || link.source_address || 'unknown');
                    const key = `whatsapp:${threadId}`;
                    if (!grouped.has(key))
                        grouped.set(key, {
                            key,
                            source: 'whatsapp',
                            threadId,
                            messages: [],
                            syntheticLinks: []
                        });
                    const conversation = grouped.get(key);
                    conversation.syntheticLinks = conversation.syntheticLinks || [];
                    conversation.syntheticLinks.push({
                        id: link.id,
                        board_id: link.board_id,
                        board_name: link.board_name,
                        auto_snapshot: link.auto_snapshot,
                        label: link.label
                    });
                });
        }
        return Array.from(grouped.values())
            .map((conversation) => {
                conversation.messages.sort(compareIncomingMessagesNewestFirst);
                const latest = conversation.messages[0] || {};
                const link = conversation.messages.find((item) => item.link_id || item.board_id || item.links?.length) || latest;
                conversation.latest = latest;
                conversation.label = incomingConversationLabel(conversation);
                conversation.chatType = link.chat_type || latest.chat_type || 'thread';
                const allLinks = (conversation.syntheticLinks || []).concat(
                    conversation.messages.flatMap((item) =>
                        Array.isArray(item.links)
                            ? item.links
                            : item.link_id
                              ? [
                                    {
                                        id: item.link_id,
                                        board_id: item.board_id,
                                        board_name: item.board_name,
                                        auto_snapshot: item.auto_snapshot
                                    }
                                ]
                              : []
                    )
                );
                conversation.links = Array.from(new Map(allLinks.filter((item) => item?.id).map((item) => [Number(item.id), item])).values());
                conversation.boardId = Number(conversation.links[0]?.board_id || link.board_id || 0);
                conversation.boardName = conversation.links[0]?.board_name || link.board_name || '';
                conversation.projectId = Number(latest.project_id) || null;
                conversation.projectIds = Array.isArray(latest.project_ids) ? latest.project_ids.map(Number) : conversation.projectId ? [conversation.projectId] : [];
                conversation.projectName = latest.project_name || conversation.projectIds.map(id => context.projects?.find(project => Number(project.id) === id)?.name).filter(Boolean).join(', ');
                conversation.linkId = Number(conversation.links[0]?.id || link.link_id || 0);
                conversation.pendingCount = conversation.messages.filter((item) => !item.processed && !item.from_me).length;
                conversation.canSnapshot = conversation.messages.some((item) => !item.processed && !item.from_me);
                conversation.hasSnapshot = conversation.messages.some((item) => item.snapshotted);
                return conversation;
            })
            .filter((conversation) => !sourceFilter || conversation.source === sourceFilter);
    }

    function incomingInitials(label) {
        return (
            String(label || '?')
                .split(/\s+/)
                .filter(Boolean)
                .slice(0, 2)
                .map((part) => part[0])
                .join('')
                .toUpperCase() || '?'
        );
    }

    function incomingAvatarHtml(conversation, large = false) {
        const initials = actions.escapeHtml(incomingInitials(conversation.label));
        const jid = String(conversation.threadId || '');
        const valid = /^(?:\d+(?::\d+)?@(?:s\.whatsapp\.net|lid)|\d+(?:-\d+)?@g\.us)$/.test(jid);
        const photo = conversation.source === 'whatsapp' && valid
            ? `<img data-incoming-avatar src="/api/tickets/whatsapp/profile-picture?jid=${encodeURIComponent(jid)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer">`
            : '';
        return `<span class="incoming-avatar${large ? ' large' : ''}" aria-hidden="true"><span>${initials}</span>${photo}</span>`;
    }

    function incomingLinkPillsHtml(links) {
        return (links || []).map((link) => `<span class="incoming-board-pill">${actions.escapeHtml(link.board_name || 'Board')}</span>`).join('');
    }


    const INCOMING_SEEN_KEY = 'decisions.incoming.conversationSeenAt';
    const seenConversations = {};

    function incomingSeenMap() {
        try {
            const raw = JSON.parse(localStorage.getItem(INCOMING_SEEN_KEY) || '{}');
            return { ...(raw && typeof raw === 'object' ? raw : {}), ...seenConversations };
        } catch (_) {
            return { ...seenConversations };
        }
    }

    function conversationLatestIncomingTs(conversation) {
        return Math.max(
            0,
            ...(conversation.messages || [])
                .filter((item) => !item.from_me)
                .map((item) => Date.parse(item.created_at) || 0)
        );
    }

    function conversationShowsNewDot(conversation) {
        if (!conversation?.pendingCount) return false;
        const latest = conversationLatestIncomingTs(conversation);
        if (!latest) return false;
        const seenAt = Number(incomingSeenMap()[conversation.key] || 0);
        return latest > seenAt;
    }

    function markConversationSeen(conversationKey, conversation) {
        if (!conversationKey) return;
        const map = incomingSeenMap();
        const latest = conversation ? conversationLatestIncomingTs(conversation) : 0;
        map[conversationKey] = latest || Date.now();
        seenConversations[conversationKey] = map[conversationKey];
        try { localStorage.setItem(INCOMING_SEEN_KEY, JSON.stringify(map)); } catch (_) { /* In-memory acknowledgement still works. */ }
    }

    function selectIncomingConversation(key, { updateUrl = true } = {}) {
        state.selectedIncomingConversationKey = key || '';
        const conversation = incomingConversations('whatsapp').find(row => row.key === key);
        if (conversation) markConversationSeen(key, conversation);
        state.incomingMobileDetail = true;
        if (updateUrl) syncIncomingUrl();
        if (key) void ensureIncomingSourceDrafts(key, { force: true });
        renderIncomingWorkspace();
        window.requestAnimationFrame(() => scrollIncomingWhatsAppToLatest());
    }

    function proposalsForWhatsAppThread(conversation) {
        const thread = String(conversation?.threadId || conversation?.key || '');
        if (!thread) return [];
        return (state.incomingProposals || []).filter((proposal) => {
            const sourceThread = String(proposal.source_thread_id || '');
            const id = String(proposal.id || '');
            return sourceThread === thread || id.endsWith(`:${thread}`) || id.includes(thread);
        });
    }

    // 2026-11-12 WhatsApp voice-note Transcribe: same endpoint, labels and states as the Kanban
    // WhatsApp Transcribe action and the phone remote app. POST .../analyze-media (no body) saves
    // "[Transcription] text" into the message caption, so later loads show the text without a button.
    const WA_VOICE_PLACEHOLDER = /^(?:voice|audio|ptt) attachment$/i;
    const WA_TRANSCRIPT_PREFIX = /^\[(?:Transcription|Transcript)\]\s*/i;
    const whatsappTranscribeJobs = new Map();

    function isWhatsAppVoiceItem(item) {
        const type = String(item?.media_type || '').toLowerCase();
        const mime = String(item?.media_mime_type || '').toLowerCase();
        return ['audio', 'voice', 'ptt'].includes(type) || mime.startsWith('audio/');
    }

    function splitWhatsAppTranscript(item) {
        const raw = String(item?.text || '').trim();
        const lines = raw ? raw.split(/\r?\n/) : [];
        const at = lines.findIndex(line => WA_TRANSCRIPT_PREFIX.test(line.trim()));
        let body = raw;
        let transcript = '';
        if (at >= 0) {
            transcript = [lines[at].trim().replace(WA_TRANSCRIPT_PREFIX, ''), ...lines.slice(at + 1)].join('\n').trim();
            body = lines.slice(0, at).join('\n').trim();
        }
        const job = whatsappTranscribeJobs.get(Number(item?.database_id));
        if (!transcript && job?.text) transcript = job.text;
        return { body, transcript };
    }

    function whatsappTranscribeErrorText(error) {
        const status = Number(error?.status || 0);
        if (status === 409) return 'The audio isn\'t downloaded yet. Play the voice note once, then tap Retry.';
        if (status === 404) return 'The voice note file couldn\'t be found on this computer.';
        if (status === 422) return 'No speech was found in this voice note.';
        if (status >= 500) return 'Transcription failed. Try again.';
        return error?.message || 'Transcription failed. Try again.';
    }

    function whatsappVoiceTranscriptHtml(item, transcript) {
        const id = Number(item.database_id);
        return `<div class="incoming-wa-transcript" data-wa-transcript="${id}"><div class="incoming-wa-transcript-head"><span>Transcription</span><button type="button" class="incoming-wa-transcribe-btn" data-wa-transcript-copy="${id}" aria-label="Copy transcription">Copy</button></div><p>${actions.escapeHtml(transcript)}</p></div>`;
    }

    function whatsappVoiceTranscribeHtml(item) {
        const id = Number(item.database_id);
        const job = whatsappTranscribeJobs.get(id) || {};
        const label = job.pending ? 'Transcribing\u2026' : job.error ? 'Retry' : 'Transcribe';
        const error = job.error && !job.pending ? `<p class="incoming-wa-transcribe-error" role="status">${actions.escapeHtml(job.error)}</p>` : '';
        return `<div class="incoming-wa-transcribe"><button type="button" class="incoming-wa-transcribe-btn${job.pending ? ' is-loading' : ''}" data-wa-transcribe="${id}" aria-label="${job.error ? 'Retry transcription' : 'Transcribe voice note'}"${job.pending ? ' disabled aria-busy="true"' : ''}>${label}</button>${error}</div>`;
    }

    function whatsappMessageBubbleHtml(item, conversation) {
        let textHtml = item.text ? `<p>${actions.escapeHtml(item.text)}</p>` : '';
        let voiceHtml = '';
        if (isWhatsAppVoiceItem(item) && Number(item.database_id) > 0) {
            const { body, transcript } = splitWhatsAppTranscript(item);
            if (transcript) {
                textHtml = body && !WA_VOICE_PLACEHOLDER.test(body) ? `<p>${actions.escapeHtml(body)}</p>` : '';
                voiceHtml = whatsappVoiceTranscriptHtml(item, transcript);
            } else if (!body || WA_VOICE_PLACEHOLDER.test(body)) {
                voiceHtml = whatsappVoiceTranscribeHtml(item);
            }
        }
        const canCopy = Boolean(textHtml || (voiceHtml && splitWhatsAppTranscript(item).transcript));
        const copy = `<button type="button" class="incoming-wa-message-copy" data-wa-message-copy aria-label="Copy message" title="${canCopy ? 'Copy message' : 'No message text to copy'}"${canCopy ? '' : ' disabled'}><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg></button>`;
        return `<div class="incoming-message-bubble${item.from_me ? ' outgoing' : ' incoming'}" data-incoming-msg="${actions.escapeHtml(incomingItemKey(item))}" data-wa-mid="${actions.escapeHtml(item.source_message_id || '')}"><small>${actions.escapeHtml(item.from_me ? 'You' : item.sender || conversation.label)}</small>${incomingMediaHtml(item)}${textHtml}${voiceHtml}<div class="incoming-wa-message-footer">${copy}<time>${actions.escapeHtml(actions.formatDateTime(item.created_at))}</time></div></div>`;
    }

    function applyWhatsAppTranscript(conversation, id, text) {
        const block = `[Transcription] ${text}`;
        const patch = (item) => {
            if (!item || Number(item.database_id) !== id) return;
            const current = String(item.text || '').trim();
            const kept = WA_VOICE_PLACEHOLDER.test(current) ? '' : current.split(/\r?\n/).filter(line => !WA_TRANSCRIPT_PREFIX.test(line.trim())).join('\n').trim();
            item.text = kept ? `${kept}\n${block}` : block;
        };
        (state.incoming || []).forEach(patch);
        whatsappReaderState(conversation.key).items.forEach(patch);
        (conversation.messages || []).forEach(patch);
    }

    async function transcribeWhatsAppVoice(conversation, id) {
        if (!(id > 0)) return;
        const job = whatsappTranscribeJobs.get(id) || {};
        if (job.pending) return;
        whatsappTranscribeJobs.set(id, { pending: true, error: '', text: '' });
        repaintSelectedWhatsApp(conversation.key);
        try {
            const result = await actions.api(`/tickets/whatsapp/messages/${encodeURIComponent(id)}/analyze-media`, { method: 'POST' });
            const text = String(result?.text || '').trim();
            if (!result || result.success !== true || !text) throw new Error(result?.error || result?.detail || 'Transcription failed. Try again.');
            whatsappTranscribeJobs.set(id, { pending: false, error: '', text });
            applyWhatsAppTranscript(conversation, id, text);
        } catch (error) {
            whatsappTranscribeJobs.set(id, { pending: false, error: whatsappTranscribeErrorText(error), text: '' });
        } finally {
            repaintSelectedWhatsApp(conversation.key);
        }
    }

    async function copyWhatsAppTranscript(conversation, id) {
        const view = whatsappReaderState(conversation.key);
        const item = [...view.items.values(), ...(conversation.messages || [])].find(row => Number(row.database_id) === id);
        const text = item ? splitWhatsAppTranscript(item).transcript : (whatsappTranscribeJobs.get(id)?.text || '');
        if (!text) return;
        try {
            await navigator.clipboard.writeText(text);
            actions.toast('Transcription copied.');
        } catch (_) {
            actions.toast('Could not copy the transcription. Check clipboard permissions and try again.', 'error');
        }
    }

    function whatsappProposalMarkerHtml(kind, proposal) {
        const title = String(proposal.title || 'Proposal').trim() || 'Proposal';
        const label = kind === 'start' ? `Proposal: ${title} start` : `Proposal: ${title} end`;
        return `<div class="incoming-proposal-marker" data-proposal-marker="${actions.escapeHtml(kind)}" data-proposal-id="${actions.escapeHtml(proposal.id || '')}" role="separator"><span>${actions.escapeHtml(label)}</span></div>`;
    }

    function whatsappMessagesWithProposalMarkers(conversation) {
        const ordered = conversation.messages.slice().reverse();
        const proposals = proposalsForWhatsAppThread(conversation);
        const startAt = new Map();
        const endAt = new Map();
        proposals.forEach((proposal) => {
            const ids = new Set((proposal.message_ids || []).map((value) => String(value)));
            if (!ids.size) return;
            let first = -1;
            let last = -1;
            ordered.forEach((item, index) => {
                const mid = String(item.source_message_id || '');
                if (!mid || !ids.has(mid)) return;
                if (first < 0) first = index;
                last = index;
            });
            if (first < 0) return;
            const starts = startAt.get(first) || [];
            starts.push(proposal);
            startAt.set(first, starts);
            const ends = endAt.get(last) || [];
            ends.push(proposal);
            endAt.set(last, ends);
        });
        return ordered
            .map((item, index) => {
                const before = (startAt.get(index) || []).map((proposal) => whatsappProposalMarkerHtml('start', proposal)).join('');
                const bubble = whatsappMessageBubbleHtml(item, conversation);
                const after = (endAt.get(index) || []).map((proposal) => whatsappProposalMarkerHtml('end', proposal)).join('');
                return `${before}${bubble}${after}`;
            })
            .join('');
    }

    function mailMessageCardHtml(item) {
        return renderMailMessageCardHtml(item, {
            escapeHtml: actions.escapeHtml,
            formatDateTime: actions.formatDateTime,
            incomingItemKey,
        });
    }

    function incomingConversationRowHtml(conversation) {
        const latest = conversation.latest || {};
        const selected = state.selectedIncomingConversationKey === conversation.key;
        const direction = latest.from_me ? 'You: ' : '';
        const showDot = conversationShowsNewDot(conversation);
        return `<button type="button" class="incoming-conversation-row${showDot ? ' pending' : ''}${selected ? ' selected' : ''}" data-patch-key="${actions.escapeHtml(conversation.key)}" data-incoming-conversation="${actions.escapeHtml(conversation.key)}" aria-pressed="${selected}">${incomingAvatarHtml(conversation)}<span class="incoming-row-copy"><span class="incoming-row-title"><strong>${actions.escapeHtml(conversation.label)}</strong><time>${actions.escapeHtml(actions.formatDateTime(latest.created_at))}</time></span><span class="incoming-row-preview">${actions.escapeHtml(direction + (latest.text || (latest.media_type ? `${latest.media_type} attachment` : 'No message text')))}</span><span class="incoming-row-meta">${incomingLinkPillsHtml(conversation.links)}${showDot ? `<span class="incoming-new-dot" data-incoming-mark-seen="${actions.escapeHtml(conversation.key)}" role="button" tabindex="0" title="Mark as seen" aria-label="Mark conversation as seen"></span>` : ''}</span></span><span class="incoming-row-more" data-incoming-manage aria-label="Manage ${actions.escapeHtml(conversation.label)}" title="View information or link to a board">•••</span></button>`;
    }

    function incomingMediaHtml(item) {
        if (!item.media_type || !item.database_id) return '';
        const url = `/api/tickets/whatsapp/relay-media/${Number(item.database_id)}?wa_key=${encodeURIComponent(item.source_message_id || '')}`;
        const type = String(item.media_type || '').toLowerCase();
        const mime = String(item.media_mime_type || '').toLowerCase();
        if (type === 'image' || type === 'photo' || mime.startsWith('image/'))
            return `<a href="${url}" target="_blank" rel="noopener"><img class="incoming-media-image" src="${url}" alt="${actions.escapeHtml(item.media_filename || 'WhatsApp image')}" loading="lazy"></a>`;
        if (['audio', 'voice', 'ptt'].includes(type) || mime.startsWith('audio/'))
            return `<audio class="incoming-media-audio" controls preload="none" src="${url}&format=m4a"></audio>`;
        if (type === 'video' || mime.startsWith('video/')) return `<video class="incoming-media-video" controls preload="metadata" src="${url}"></video>`;
        return `<a class="incoming-media-file" href="${url}" target="_blank" rel="noopener">Open ${actions.escapeHtml(item.media_filename || `${type || 'file'} attachment`)}</a>`;
    }

    function incomingSourceDraftState(key) {
        if (!incomingSourceDrafts.has(key)) {
            incomingSourceDrafts.set(key, { drafts: [], loaded: false, loading: false, error: '' });
        }
        return incomingSourceDrafts.get(key);
    }

    async function ensureIncomingSourceDrafts(key, { force = false } = {}) {
        if (!key || context.embeddedProposalReview) return;
        const entry = incomingSourceDraftState(key);
        if (entry.loading) return incomingSourceDraftLoads.get(key);
        if (entry.loaded && !force) return;
        entry.loading = true;
        const request = actions.api(`/workflows/studio/incoming/source-replies?${new URLSearchParams({ source_key: key })}`, { cache: 'no-store' })
            .then((result) => {
                entry.drafts = Array.isArray(result?.drafts) ? result.drafts : [];
                entry.error = '';
            })
            .catch((error) => {
                entry.error = error?.message || 'Could not load the draft.';
            })
            .finally(() => {
                entry.loading = false;
                entry.loaded = true;
                incomingSourceDraftLoads.delete(key);
                repaintSelectedWhatsApp(key, 'preserve');
            });
        incomingSourceDraftLoads.set(key, request);
        return request;
    }

    async function ensureIncomingDraftTrust(chatId, conversationKey) {
        const id = Number(chatId || 0);
        if (!id || incomingDraftTrust.has(id) || incomingDraftTrustLoads.has(id)) return;
        incomingDraftTrustLoads.add(id);
        try {
            const resp = await actions.api(`/workflows/studio/tasks/${id}/trust`).catch(() => null);
            const status = String(resp?.scorecard?.status || 'incomplete').toLowerCase();
            incomingDraftTrust.set(id, ['verified', 'blocked', 'incomplete'].includes(status) ? status : 'incomplete');
        } catch (_) {
            incomingDraftTrust.set(id, 'incomplete');
        } finally {
            incomingDraftTrustLoads.delete(id);
            repaintSelectedWhatsApp(conversationKey, 'preserve');
        }
    }

    function incomingSourceDraftHtml(conversation) {
        const entry = incomingSourceDraftState(conversation.key);
        const draft = (entry.drafts || []).find((row) => ['draft', 'sending', 'unconfirmed'].includes(row.status));
        if (!draft) return '';
        const locked = draft.status !== 'draft';
        const statusLabel = draft.status === 'sending' ? 'Sending — await confirmation'
            : draft.status === 'unconfirmed' ? 'Send unconfirmed — check the conversation'
                : 'Draft — not sent';
        const actionLabel = locked ? 'Open in thread' : 'Approve and send';
        const trustStatus = incomingDraftTrust.get(Number(draft.chat_id)) || '';
        const trustLabel = trustStatus === 'verified' ? 'Proof verified' : trustStatus === 'blocked' ? 'Proof blocked' : trustStatus === 'incomplete' ? 'Proof incomplete' : 'Checking proof';
        return `<section class="incoming-source-draft" data-incoming-source-draft data-draft-id="${actions.escapeHtml(draft.id)}" data-draft-chat="${Number(draft.chat_id)}">
            <header><strong>Draft reply</strong><span class="incoming-source-draft-badge">${actions.escapeHtml(statusLabel)}</span><span class="incoming-source-draft-trust status-${actions.escapeHtml(trustStatus || 'checking')}">${actions.escapeHtml(trustLabel)}</span></header>
            <textarea rows="4" aria-label="Draft reply"${locked ? ' readonly' : ''}>${actions.escapeHtml(draft.text || '')}</textarea>
            <div class="incoming-source-draft-actions">
                <button type="button" class="proposal-btn ghost" data-incoming-draft-open>Open in thread</button>
                <button type="button" class="proposal-btn ghost" data-incoming-draft-copy>Copy</button>
                ${locked ? '' : '<button type="button" class="proposal-btn ghost" data-incoming-draft-cancel>Discard</button>'}
                ${locked ? '' : `<button type="button" class="proposal-btn primary" data-incoming-draft-approve>${actionLabel}</button>`}
            </div>
            <p class="incoming-source-draft-status" role="status"></p>
        </section>`;
    }

    function bindIncomingSourceDraft(reader, conversation) {
        const panel = reader?.querySelector('[data-incoming-source-draft]');
        if (!panel) return;
        const draft = (incomingSourceDraftState(conversation.key).drafts || []).find((row) => row.id === panel.dataset.draftId);
        if (!draft) return;
        void ensureIncomingDraftTrust(draft.chat_id, conversation.key);
        const text = panel.querySelector('textarea');
        const status = panel.querySelector('.incoming-source-draft-status');
        const showStatus = (message, error = false) => {
            if (!status) return;
            status.textContent = message || '';
            status.classList.toggle('error', Boolean(error));
        };
        panel.querySelector('[data-incoming-draft-copy]')?.addEventListener('click', async () => {
            try {
                await navigator.clipboard.writeText(text?.value || draft.text || '');
                actions.toast('Draft copied.');
            } catch (_) {
                actions.toast('Could not copy the draft. Check clipboard permissions and try again.', 'error');
            }
        });
        panel.querySelector('[data-incoming-draft-open]')?.addEventListener('click', async () => {
            await actions.loadChat(Number(draft.chat_id));
        });
        panel.querySelector('[data-incoming-draft-cancel]')?.addEventListener('click', async () => {
            showStatus('Discarding draft...');
            try {
                await actions.api(`/workflows/studio/tasks/${Number(draft.chat_id)}/source-replies/${encodeURIComponent(draft.id)}/cancel`, { method: 'POST', body: {} });
                const entry = incomingSourceDraftState(conversation.key);
                entry.drafts = entry.drafts.filter((row) => row.id !== draft.id);
                repaintSelectedWhatsApp(conversation.key, 'preserve');
            } catch (error) {
                showStatus(error.message || 'Could not discard the draft.', true);
            }
        });
        panel.querySelector('[data-incoming-draft-approve]')?.addEventListener('click', async () => {
            const approvedText = (text?.value || '').trim();
            if (!approvedText) { showStatus('Reply text is required.', true); return; }
            showStatus('Sending...');
            try {
                const result = await actions.api(`/workflows/studio/tasks/${Number(draft.chat_id)}/source-replies/${encodeURIComponent(draft.id)}/approve`, {
                    method: 'POST', body: { approved: true, text: approvedText },
                });
                const entry = incomingSourceDraftState(conversation.key);
                entry.drafts = entry.drafts.filter((row) => row.id !== draft.id);
                repaintSelectedWhatsApp(conversation.key, 'preserve');
                actions.toast(result?.already_sent ? 'This reply was already sent.' : 'Reply sent.');
            } catch (error) {
                showStatus(error.message || 'Could not send the reply. Check the original conversation.', true);
            }
        });
        if (text && draft.status === 'draft') {
            text.addEventListener('input', () => showStatus(''));
        }
    }

    function whatsappReaderState(key) {
        if (!whatsappReaders.has(key)) {
            whatsappReaders.set(key, { text: '', items: new Map(), beforeId: null, hasOlder: true });
        }
        return whatsappReaders.get(key);
    }

    function whatsappReplyJid(conversation) {
        const jid = conversation.threadId;
        if (/^[^\s@]+@(?:g\.us|s\.whatsapp\.net|lid)$/.test(jid)) return jid;
        return conversation.chatType === 'private' && /^\d+$/.test(jid) ? `${jid}@s.whatsapp.net` : '';
    }

    function incomingWhatsAppReaderHtml(conversation) {
        if (!conversation)
            return '<div class="incoming-reader-empty"><strong>Select a conversation</strong><p>Linked conversations are kept at the top.</p></div>';
        const view = whatsappReaderState(conversation.key);
        const allMessages = new Map(view.items);
        for (const item of conversation.messages) allMessages.set(incomingItemKey(item), item);
        const ordered = [...allMessages.values()].sort(compareIncomingMessagesNewestFirst);
        const messages = whatsappMessagesWithProposalMarkers({ ...conversation, messages: ordered });
        const older = view.hasOlder ? `<button type="button" class="proposal-btn ghost" data-wa-older${view.loadingOlder ? ' disabled' : ''}>${view.loadingOlder ? 'Loading...' : 'Load older messages'}</button>` : '';
        const reply = whatsappReplyJid(conversation) ? `
            <form class="incoming-whatsapp-compose" data-wa-compose>
                <div class="incoming-whatsapp-compose-controls">
                    <textarea rows="1" aria-label="WhatsApp message" placeholder="Type a message"${view.sending ? ' readonly' : ''}>${actions.escapeHtml(view.text)}</textarea>
                    <button type="submit" aria-label="Send WhatsApp message"${view.sending || !view.text.trim() ? ' disabled' : ''}>
                        <svg width="19" height="19" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M3 20.5 22 12 3 3.5v6.6l11 1.9-11 1.9z"/></svg>
                    </button>
                </div>
                <p role="status" class="${view.sendError ? 'error' : ''}">${actions.escapeHtml(view.sending ? 'Sending...' : view.sendStatus || '')}</p>
            </form>` : '';
        const draftPanel = incomingSourceDraftHtml(conversation);
        return `<header class="incoming-whatsapp-reader-header">${incomingAvatarHtml(conversation, true)}<div><h3>${actions.escapeHtml(conversation.label)}</h3><p>${conversation.chatType === 'group' ? 'WhatsApp group' : 'WhatsApp contact'}</p></div><button type="button" data-incoming-manage aria-label="Manage ${actions.escapeHtml(conversation.label)}">•••</button></header><div class="incoming-whatsapp-messages"><div class="incoming-whatsapp-history">${older}${view.historyError ? `<p class="error" role="status">${actions.escapeHtml(view.historyError)}</p>` : ''}</div>${messages}</div>${draftPanel}${reply}`;
    }

    function paintWhatsAppReader(conversation, scroll = 'preserve') {
        const reader = el('incoming-whatsapp-reader');
        const previousMessages = reader.querySelector('.incoming-whatsapp-messages');
        const previousInput = reader.querySelector('[data-wa-compose] textarea');
        const sameThread = conversation && reader.dataset.thread === conversation.key;
        const keepFocus = sameThread && document.activeElement === previousInput && previousInput;
        const top = previousMessages?.scrollTop || 0;
        const height = previousMessages?.scrollHeight || 0;
        const atBottom = whatsappMessagesAtBottom(previousMessages);
        reader.dataset.thread = conversation?.key || '';
        reader.innerHTML = incomingWhatsAppReaderHtml(conversation);
        bindIncomingActions(reader);
        bindIncomingSourceDraft(reader, conversation);
        const messages = reader.querySelector('.incoming-whatsapp-messages');
        if (!messages) return;
        messages.addEventListener('scroll', () => maybeClearWhatsAppUnreadFromVisibility(), { passive: true });
        if (sameThread && scroll === 'older') messages.scrollTop = top + messages.scrollHeight - height;
        else if (sameThread && scroll === 'preserve' && !atBottom) messages.scrollTop = top;
        else {
            messages.scrollTop = messages.scrollHeight;
            scrollIncomingWhatsAppToLatest();
        }
        if (!context.embeddedProposalReview && conversation?.key) {
            void ensureIncomingSourceDrafts(conversation.key);
        }
        const form = reader.querySelector('[data-wa-compose]');
        if (form) {
            const input = form.querySelector('textarea');
            const view = whatsappReaderState(conversation.key);
            input.addEventListener('input', () => {
                view.text = input.value;
                form.querySelector('button').disabled = !view.text.trim() || view.sending;
            });
            input.addEventListener('keydown', event => {
                if (event.key !== 'Enter' || event.shiftKey || event.isComposing) return;
                event.preventDefault();
                form.requestSubmit();
            });
            form.addEventListener('submit', event => {
                event.preventDefault();
                sendIncomingWhatsApp(conversation);
            });
            if (keepFocus) {
                input.focus({ preventScroll: true });
                input.setSelectionRange(previousInput.selectionStart, previousInput.selectionEnd);
            }
        }
        reader.querySelector('[data-wa-older]')?.addEventListener('click', () => loadOlderWhatsApp(conversation));
        bindWhatsAppVoiceButtons(reader, conversation);
    }

    // Also used for voice notes appended live (patchIncomingInPlace), which skip paintWhatsAppReader.
    function bindWhatsAppVoiceButtons(root, conversation) {
        root?.querySelectorAll('[data-wa-message-copy]:not([data-wa-bound])').forEach(button => {
            button.dataset.waBound = '1';
            button.addEventListener('click', async event => {
                event.preventDefault();
                event.stopPropagation();
                const bubble = button.closest('.incoming-message-bubble');
                const text = [...bubble.querySelectorAll(':scope > p, .incoming-wa-transcript > p')]
                    .map(node => node.textContent).join('\n\n');
                if (!text) return;
                button.disabled = true;
                try {
                    await navigator.clipboard.writeText(text);
                    actions.toast('Message copied.');
                } catch (_) {
                    actions.toast('Could not copy the message. Check clipboard permissions and try again.', 'error');
                } finally {
                    button.disabled = false;
                }
            });
        });
        root?.querySelectorAll('[data-wa-transcribe]:not([data-wa-bound]), [data-wa-transcript-copy]:not([data-wa-bound])').forEach(button => {
            button.dataset.waBound = '1';
            button.addEventListener('click', event => {
                event.preventDefault();
                event.stopPropagation();
                if (button.dataset.waTranscribe) transcribeWhatsAppVoice(conversation, Number(button.dataset.waTranscribe));
                else copyWhatsAppTranscript(conversation, Number(button.dataset.waTranscriptCopy));
            });
        });
    }

    function repaintSelectedWhatsApp(key, scroll) {
        if (context.workspaceMode !== 'incoming' || state.incomingFilter !== 'whatsapp'
            || state.selectedIncomingConversationKey !== key) return;
        const selected = incomingConversations('whatsapp').find(row => row.key === key);
        if (selected) paintWhatsAppReader(selected, scroll);
    }

    async function fetchWhatsAppHistory(conversation, beforeId = 0) {
        const query = new URLSearchParams({ thread_id: conversation.threadId, before_id: String(beforeId) });
        return actions.api(`/workflows/studio/incoming/whatsapp/history?${query}`, { cache: 'no-store' });
    }

    async function loadOlderWhatsApp(conversation) {
        const view = whatsappReaderState(conversation.key);
        if (view.loadingOlder || !view.hasOlder) return;
        view.loadingOlder = true;
        view.historyError = '';
        repaintSelectedWhatsApp(conversation.key);
        try {
            const first = [...conversation.messages].sort((a, b) =>
                (Date.parse(a.source_sent_at) || 0) - (Date.parse(b.source_sent_at) || 0)
                || Number(a.database_id || 0) - Number(b.database_id || 0)).find(item => item.database_id);
            const data = await fetchWhatsAppHistory(conversation, view.beforeId ?? first?.database_id ?? 0);
            for (const item of data.items || []) view.items.set(incomingItemKey(item), item);
            view.beforeId = data.items?.at(-1)?.database_id ?? view.beforeId;
            view.hasOlder = Boolean(data.has_older);
        } catch (error) {
            view.historyError = error.message || 'Could not load older messages. Try again.';
        } finally {
            view.loadingOlder = false;
            repaintSelectedWhatsApp(conversation.key, 'older');
        }
    }

    async function sendIncomingWhatsApp(conversation) {
        const view = whatsappReaderState(conversation.key);
        const text = view.text.trim();
        const jid = whatsappReplyJid(conversation);
        if (!jid || !text || view.sending) return;
        const sentAt = Math.floor(Date.now() / 1000) * 1000;
        const known = new Set([...view.items.keys(), ...conversation.messages.map(incomingItemKey)]);
        view.sending = true;
        view.sendError = false;
        view.sendStatus = '';
        repaintSelectedWhatsApp(conversation.key);
        try {
            const result = await actions.api('/tickets/whatsapp/send', { method: 'POST', body: { jid, text } });
            if (!result.success) throw new Error(result.error || 'WhatsApp did not accept the message.');
            view.text = '';
            view.sendStatus = 'Submitted to WhatsApp.';
            refreshSentWhatsApp(conversation, text, sentAt, known);
        } catch (error) {
            view.sendError = true;
            view.sendStatus = error.message || 'Could not send the message. Try again.';
        } finally {
            view.sending = false;
            repaintSelectedWhatsApp(conversation.key);
        }
    }

    async function refreshSentWhatsApp(conversation, text, sentAt, known) {
        const view = whatsappReaderState(conversation.key);
        for (const delay of [500, 1500, 3000]) {
            await new Promise(resolve => setTimeout(resolve, delay));
            try {
                const data = await fetchWhatsAppHistory(conversation);
                const echo = (data.items || []).find(item => item.from_me && item.text === text
                    && !known.has(incomingItemKey(item)) && Date.parse(item.created_at) >= sentAt);
                if (!echo) continue;
                const key = incomingItemKey(echo);
                view.items.set(key, echo);
                if (!state.incoming.some(item => incomingItemKey(item) === key)) {
                    state.incoming.unshift(echo);
                    refreshWhatsAppConversationRow(conversation.key);
                }
                repaintSelectedWhatsApp(conversation.key);
                return;
            } catch (_) {
                // The relay accepted the request. Retrying the read cannot resend it.
            }
        }
    }

    function whatsappMessagesAtBottom(messages) {
        if (!messages) return false;
        return messages.scrollHeight - messages.scrollTop - messages.clientHeight <= 24;
    }

    function refreshWhatsAppConversationRow(conversationKey) {
        const list = el('incoming-whatsapp-list-content');
        if (!list || !conversationKey) return;
        const conversation = incomingConversations('whatsapp').find((row) => row.key === conversationKey);
        if (!conversation) return;
        const existing = list.querySelector(`[data-incoming-conversation="${CSS.escape(conversationKey)}"]`);
        if (!existing) return;
        const wrap = document.createElement('div');
        wrap.innerHTML = incomingConversationRowHtml(conversation);
        const next = wrap.firstElementChild;
        if (!next) return;
        existing.replaceWith(next);
        next.addEventListener('click', () => {
            selectIncomingConversation(next.dataset.incomingConversation);
        });
        next.addEventListener('contextmenu', (event) => {
            event.preventDefault();
            openIncomingLinkDialog(next.dataset.incomingConversation || '');
        });
        bindIncomingActions(next);
    }

    function maybeClearWhatsAppUnreadFromVisibility() {
        const key = state.selectedIncomingConversationKey;
        if (!key) return;
        const messages = el('incoming-whatsapp-reader')?.querySelector('.incoming-whatsapp-messages');
        if (!whatsappMessagesAtBottom(messages)) return;
        const conversation = incomingConversations('whatsapp').find((row) => row.key === key);
        if (!conversationShowsNewDot(conversation)) return;
        markConversationSeen(key, conversation);
        refreshWhatsAppConversationRow(key);
    }

    function scrollIncomingWhatsAppToLatest() {
        const reader = el('incoming-whatsapp-reader');
        if (!reader) return;
        const scroll = () => {
            const messages = reader.querySelector('.incoming-whatsapp-messages');
            if (!messages) return;
            messages.scrollTop = messages.scrollHeight;
            maybeClearWhatsAppUnreadFromVisibility();
        };
        scroll();
        window.requestAnimationFrame(scroll);
        window.requestAnimationFrame(() => window.requestAnimationFrame(scroll));
        window.setTimeout(scroll, 120);
        const messages = reader.querySelector('.incoming-whatsapp-messages');
        messages?.querySelectorAll('img, video').forEach((media) => {
            media.addEventListener(media.tagName === 'VIDEO' ? 'loadedmetadata' : 'load', scroll, { once: true });
        });
        // Short threads that already fit still count as "latest visible".
        window.requestAnimationFrame(() => maybeClearWhatsAppUnreadFromVisibility());
    }

    function mailThreadButtonHtml(conversation, selectedKey, dataAttribute) {
        const latest = conversation.latest || {};
        const preview = latest.snippet || latest.text || 'No message text';
        const project = conversation.projectName ? `<small class="incoming-mail-project-name">${actions.escapeHtml(conversation.projectName)}</small>` : '';
        return `<button type="button" class="incoming-gmail-thread${conversation.pendingCount ? ' unread' : ''}${selectedKey === conversation.key ? ' selected' : ''}" data-patch-key="${actions.escapeHtml(conversation.key)}" ${dataAttribute}="${actions.escapeHtml(conversation.key)}"><span><strong>${actions.escapeHtml(conversation.label || '(No subject)')}</strong><time>${actions.escapeHtml(actions.formatDateTime(latest.created_at))}</time></span><small>${actions.escapeHtml(latest.sender || 'Unknown sender')}</small><p>${actions.escapeHtml(preview)}</p>${project}</button>`;
    }

    function bindMailThread(button, source) {
        if (!button || button.dataset.incomingThreadBound === '1') return;
        button.dataset.incomingThreadBound = '1';
        const config = MAIL_CHANNELS[source];
        const key = button.dataset[config.dataKey];
        button.addEventListener('click', () => {
            state[config.stateKey] = key;
            state.incomingMobileDetail = true;
            syncIncomingUrl();
            renderIncomingWorkspace();
        });
        button.addEventListener('contextmenu', event => {
            event.preventDefault();
            openMailProjectDialog(key);
        });
    }

    let mailProjectConversation = null;
    function openMailProjectDialog(key) {
        const dialog = el('incoming-mail-project-dialog');
        if (!dialog || dialog.open) return;
        const conversation = incomingConversations('').find(row => row.key === key && ['gmail', 'mailshot'].includes(row.source));
        const received = conversation?.messages.find(item => !item.from_me && !(item.labels || []).includes('SENT') && item.source_message_id);
        if (!received) return;
        mailProjectConversation = { ...conversation, assignmentMessage: received };
        el('incoming-mail-project-title').textContent = 'Manage sender projects';
        el('incoming-mail-project-subject').textContent = conversation.label;
        const select = el('incoming-mail-project-select');
        select.replaceChildren(new Option('Choose project', ''));
        const projects = [...(context.projects || [])].filter(project => !project.agent_ignored)
            .sort((a, b) => String(a.name).localeCompare(String(b.name)));
        projects.forEach(project => select.add(new Option(project.name, project.id, false, Number(project.id) === conversation.projectId)));
        const current = el('incoming-mail-project-current');
        current.replaceChildren();
        conversation.projectIds.forEach(projectId => {
            const project = projects.find(row => Number(row.id) === projectId);
            const row = document.createElement('div');
            const name = document.createElement('span');
            name.textContent = project?.name || `Project ${projectId}`;
            const remove = document.createElement('button');
            remove.type = 'button';
            remove.textContent = 'Remove';
            remove.setAttribute('aria-label', `Unlink ${name.textContent} from sender`);
            remove.addEventListener('click', () => changeMailProject(projectId, true));
            row.append(name, remove);
            current.append(row);
        });
        el('incoming-mail-project-error').classList.add('hidden');
        dialog.showModal();
        select.focus();
    }

    async function saveMailProject(event) {
        event.preventDefault();
        return changeMailProject(Number(el('incoming-mail-project-select').value), false);
    }

    async function changeMailProject(projectId, remove) {
        const conversation = mailProjectConversation;
        const form = el('incoming-mail-project-form');
        const select = el('incoming-mail-project-select');
        const controls = [...form.querySelectorAll('button, select')];
        const errorNode = el('incoming-mail-project-error');
        if (!conversation || !projectId || select.disabled) return;
        controls.forEach(control => { control.disabled = true; });
        errorNode.classList.add('hidden');
        try {
            const result = await actions.api('/workflows/studio/incoming/mail/project', {
                method: 'PUT', body: { source: conversation.source, thread_id: conversation.threadId,
                    message_id: conversation.assignmentMessage.source_message_id, project_id: projectId,
                    ...(remove ? { remove: true } : {}) }
            });
            ++channelLoadSeq;
            state.incomingLoadedAt = 0;
            await refreshIncomingData();
            el('incoming-mail-project-dialog').close();
            if (result.synced === false) actions.toast('Saved locally. Connect Tensology to synchronize this change.', 'info');
            renderIncomingWorkspace();
            const config = MAIL_CHANNELS[conversation.source];
            const selector = `[${config.attr}="${CSS.escape(conversation.key)}"]`;
            (state[config.stateKey] === conversation.key && el(config.reader).querySelector('[data-incoming-mail-project]')
                || el(config.list).querySelector(selector))?.focus();
        } catch (error) {
            errorNode.textContent = error.data?.error || error.message || 'Could not save the project link. Try again.';
            errorNode.classList.remove('hidden');
        } finally {
            controls.forEach(control => { control.disabled = false; });
        }
    }


    function mailAttachmentBarHtml(conversation) {
        return renderMailAttachmentBarHtml(conversation, actions.escapeHtml);
    }

    function restoreQuickReply(key) {
        if (quickReplyDrafts.has(key)) return quickReplyDrafts.get(key);
        try {
            const draft = JSON.parse(window.sessionStorage.getItem(quickReplyStorageKey(key)));
            if (draft && ['idempotencyKey', 'body', 'to', 'subject', 'messageId'].every(field => typeof draft[field] === 'string')
                && draft.idempotencyKey && typeof draft.open === 'boolean') {
                quickReplyDrafts.set(key, draft);
                return draft;
            }
        } catch { /* Storage is optional in this tab. */ }
        return null;
    }

    function persistQuickReply(key, draft) {
        try {
            if (!draft?.body || draft.sent) {
                window.sessionStorage.removeItem(quickReplyStorageKey(key));
                return;
            }
            const { idempotencyKey, body, to, subject, messageId, open } = draft;
            window.sessionStorage.setItem(quickReplyStorageKey(key), JSON.stringify({
                idempotencyKey, body, to, subject, messageId, open,
                receiptStatus: draft.sending ? 'unconfirmed' : draft.receiptStatus,
                error: draft.sending ? QUICK_REPLY_UNKNOWN : draft.error,
            }));
        } catch { /* The current editor still holds its draft. */ }
    }

    function gmailReaderHtml(conversation) {
        if (!conversation)
            return '<div class="incoming-reader-empty"><strong>Select a conversation</strong><p>Choose a conversation on the left to read it here.</p></div>';
        const latest = conversation.latest || {};
        let rightActions = '';
        if (latest.ticket_id) {
            rightActions = `<button type="button" data-incoming-open-ticket="${Number(latest.ticket_id)}" data-board-id="${Number(latest.board_id || 0)}">Open ticket</button>`;
        } else {
            rightActions = `<div class="incoming-link-controls"><select data-incoming-board aria-label="Choose ticket board">${incomingBoardOptions('')}</select><button type="button" data-incoming-create-ticket data-incoming-key="${actions.escapeHtml(latest.key || '')}">Create ticket</button></div>`;
        }
        const replySource = conversation.messages.find(item => !item.from_me && !(item.labels || []).includes('SENT')) || latest;
        const draft = restoreQuickReply(conversation.key);
        const statusButton = draft?.receiptStatus
            ? `<button type="button" class="proposal-btn ghost" data-quick-reply-check${draft.checking ? ' disabled' : ''}>${draft.checking ? 'Checking...' : 'Check status'}</button>`
            : '';
        const replyTo = actions.escapeHtml(draft?.to ?? (replySource.reply_to || replySource.sender || ''));
        const replySubject = actions.escapeHtml(draft?.subject ?? mailReplySubject(conversation));
        const replyMessageId = actions.escapeHtml(draft?.messageId ?? replySource.source_message_id ?? '');
        const messages = conversation.messages.slice().reverse().map(mailMessageCardHtml).join('');
        const projectAction = latest.source_message_id
            ? `<button type="button" class="proposal-btn ghost" data-incoming-mail-project="${actions.escapeHtml(conversation.key)}">${conversation.projectIds.length ? 'Change project' : 'Link project'}</button>` : '';
        const attachmentBar = mailAttachmentBarHtml(conversation);
        return `<div class="incoming-gmail-messages">${messages}</div>${attachmentBar}<div class="incoming-quick-reply${draft?.open ? '' : ' hidden'}" data-incoming-quick-reply data-quick-reply-key="${actions.escapeHtml(conversation.key)}"><div class="incoming-quick-reply-fields"><label>To<input type="text" data-quick-reply-to value="${replyTo}" autocomplete="email"${draft?.sending ? ' disabled' : ''}></label><label>Subject<input type="text" data-quick-reply-subject value="${replySubject}"${draft?.sending ? ' disabled' : ''}></label><label>Message<textarea data-quick-reply-body rows="6" placeholder="Write your reply"${draft?.sending ? ' disabled' : ''}>${actions.escapeHtml(draft?.body || '')}</textarea></label><input type="hidden" data-quick-reply-message-id value="${replyMessageId}"></div><p role="status" data-quick-reply-status>${actions.escapeHtml(draft?.error || '')}</p><div class="incoming-quick-reply-actions"><button type="button" class="proposal-btn ghost" data-quick-reply-cancel${draft?.sending ? ' disabled' : ''}>Cancel</button>${statusButton}<button type="button" class="proposal-btn primary" data-quick-reply-send${draft?.sending || draft?.receiptStatus ? ' disabled' : ''}>${draft?.sending ? 'Sending...' : 'Send'}</button></div></div><footer class="incoming-mail-footer"><button type="button" class="proposal-btn ghost" data-incoming-quick-reply-open>Quick Reply</button><div class="incoming-mail-footer-right">${projectAction}${rightActions}</div></footer>`;
    }

    function rememberQuickReply(panel) {
        const key = panel?.dataset.quickReplyKey;
        if (!key) return null;
        const draft = quickReplyDrafts.get(key) || { idempotencyKey: crypto.randomUUID() };
        if (draft.sent) return draft;
        Object.assign(draft, {
            open: !panel.classList.contains('hidden'),
            to: panel.querySelector('[data-quick-reply-to]')?.value || '',
            subject: panel.querySelector('[data-quick-reply-subject]')?.value || '',
            body: panel.querySelector('[data-quick-reply-body]')?.value || '',
            messageId: panel.querySelector('[data-quick-reply-message-id]')?.value || '',
        });
        quickReplyDrafts.set(key, draft);
        persistQuickReply(key, draft);
        return draft;
    }

    function bindIncomingActions(root) {
        root?.querySelectorAll('[data-incoming-quick-reply]').forEach(panel => {
            panel.addEventListener('input', () => rememberQuickReply(panel));
            if (quickReplyDrafts.get(panel.dataset.quickReplyKey)?.receiptStatus) {
                panel.querySelectorAll('input,textarea').forEach(control => { control.readOnly = true; });
                panel.querySelector('[data-quick-reply-send]').disabled = true;
                panel.querySelector('[data-quick-reply-cancel]').textContent = 'Close';
            }
        });
        root.querySelectorAll('[data-incoming-avatar]').forEach((photo) => {
            const show = () => photo.classList.toggle('loaded', photo.naturalWidth > 0);
            if (photo.complete) show();
            if (photo.dataset.incomingAvatarBound === '1') return;
            photo.dataset.incomingAvatarBound = '1';
            photo.addEventListener('load', show, { once: true });
            photo.addEventListener('error', () => photo.remove(), { once: true });
        });
        if (!root) return;
        bindProposalFilePreview(root);
        root.querySelectorAll('[data-incoming-mail-project]').forEach(button =>
            button.addEventListener('click', () => openMailProjectDialog(button.dataset.incomingMailProject))
        );
        root.querySelectorAll('[data-incoming-snapshot]').forEach((button) =>
            button.addEventListener('click', () => snapshotIncomingWhatsApp(Number(button.dataset.boardId), Number(button.dataset.incomingSnapshot), button))
        );
        root.querySelectorAll('[data-incoming-manage]').forEach((button) =>
            button.addEventListener('click', (event) => {
                event.stopPropagation();
                openIncomingLinkDialog(button.closest('[data-incoming-conversation]')?.dataset.incomingConversation || state.selectedIncomingConversationKey);
            })
        );
        root.querySelectorAll('[data-incoming-create-ticket]').forEach((button) => button.addEventListener('click', () => createIncomingTicket(button)));
        root.querySelectorAll('[data-incoming-dismiss]').forEach((button) =>
            button.addEventListener('click', () => resolveIncomingEvent(Number(button.dataset.incomingDismiss), 'dismiss'))
        );
        root.querySelectorAll('[data-incoming-open-ticket]').forEach((button) =>
            button.addEventListener('click', () => openIncomingTicket(Number(button.dataset.boardId), Number(button.dataset.incomingOpenTicket)))
        );
        root.querySelectorAll('[data-incoming-mark-seen]').forEach((dot) => {
            if (dot.dataset.incomingSeenBound === '1') return;
            dot.dataset.incomingSeenBound = '1';
            const clear = (event) => {
                event.preventDefault();
                event.stopPropagation();
                const key = dot.getAttribute('data-incoming-mark-seen') || '';
                const conversation = incomingConversations('whatsapp').find((row) => row.key === key);
                markConversationSeen(key, conversation);
                renderIncomingWorkspace();
            };
            dot.addEventListener('click', clear);
            dot.addEventListener('keydown', (event) => {
                if (event.key === 'Enter' || event.key === ' ') clear(event);
            });
        });
        root.querySelectorAll('[data-incoming-quick-reply-open]').forEach((button) =>
            button.addEventListener('click', () => {
                const reader = button.closest('.incoming-gmail-reader');
                reader?.querySelector('[data-incoming-quick-reply]')?.classList.remove('hidden');
                const panel = reader?.querySelector('[data-incoming-quick-reply]');
                if (quickReplyDrafts.get(panel?.dataset.quickReplyKey)?.sent) quickReplyDrafts.delete(panel.dataset.quickReplyKey);
                rememberQuickReply(panel);
                reader?.querySelector('[data-quick-reply-body]')?.focus();
            })
        );
        root.querySelectorAll('[data-quick-reply-cancel]').forEach((button) =>
            button.addEventListener('click', () => {
                const panel = button.closest('[data-incoming-quick-reply]');
                if (!panel) return;
                panel.classList.add('hidden');
                panel.closest('.incoming-gmail-reader')?.querySelector('[data-incoming-quick-reply-open]')?.focus();
                const draft = quickReplyDrafts.get(panel.dataset.quickReplyKey);
                if (draft?.receiptStatus) {
                    draft.open = false;
                    persistQuickReply(panel.dataset.quickReplyKey, draft);
                    return;
                }
                const body = panel.querySelector('[data-quick-reply-body]');
                if (body) body.value = '';
                quickReplyDrafts.delete(panel.dataset.quickReplyKey);
                persistQuickReply(panel.dataset.quickReplyKey, null);
            })
        );
        root.querySelectorAll('[data-quick-reply-send]').forEach((button) =>
            button.addEventListener('click', () => sendIncomingQuickReply(button))
        );
        root.querySelectorAll('[data-quick-reply-check]').forEach((button) =>
            button.addEventListener('click', () => checkQuickReplyStatus(button))
        );
        bindProposalFilePreview(root);
        root.querySelectorAll('iframe.incoming-mail-html-frame').forEach((frame) => {
            const fit = () => {
                try {
                    const doc = frame.contentDocument;
                    const height = Math.max(doc?.body?.scrollHeight || 0, doc?.documentElement?.scrollHeight || 0, 120);
                    frame.style.height = `${Math.min(Math.max(height + 8, 120), 1200)}px`;
                } catch (_) {
                    frame.style.height = '320px';
                }
            };
            const scrubTrackingPixels = () => {
                try {
                    const doc = frame.contentDocument;
                    if (!doc) return;
                    [...doc.querySelectorAll('img')].forEach((img) => {
                        const dropIfTiny = () => {
                            const w = Number(img.naturalWidth || 0);
                            const h = Number(img.naturalHeight || 0);
                            if ((w > 0 && w <= 3) || (h > 0 && h <= 3)) {
                                img.remove();
                                fit();
                            }
                        };
                        if (img.complete) dropIfTiny();
                        else img.addEventListener('load', dropIfTiny, { once: true });
                    });
                } catch (_) { /* ignore cross-document races */ }
            };
            const onReady = () => {
                scrubTrackingPixels();
                fit();
            };
            frame.addEventListener('load', onReady);
            setTimeout(onReady, 50);
        });
    }

    function confirmQuickReply(panel, draft) {
        Object.assign(draft, { sent: true, open: false, body: '', receiptStatus: '', error: '' });
        persistQuickReply(panel.dataset.quickReplyKey, draft);
        panel.classList.add('hidden');
        const field = panel.querySelector('[data-quick-reply-body]');
        if (field) field.value = '';
        actions.toast('Reply sent.');
    }

    async function checkQuickReplyStatus(button) {
        const panel = button.closest('[data-incoming-quick-reply]');
        const key = panel?.dataset.quickReplyKey;
        const draft = quickReplyDrafts.get(key);
        if (!draft?.receiptStatus || draft.checking) return;
        draft.checking = true;
        button.disabled = true;
        button.textContent = 'Checking...';
        try {
            const result = await actions.api(`${QUICK_REPLY_PATH}/status?idempotency_key=${encodeURIComponent(draft.idempotencyKey)}`);
            if (quickReplyDrafts.get(key) !== draft) return;
            if (result.receipt_status === 'sent') {
                confirmQuickReply(panel, draft);
            } else {
                draft.error = result.receipt_status === 'missing'
                    ? 'No send receipt was found. The outcome is still unknown. Check the original conversation.'
                    : QUICK_REPLY_UNKNOWN;
            }
        } catch {
            draft.error = 'Could not check the saved reply status. Try checking again.';
        } finally {
            draft.checking = false;
            if (quickReplyDrafts.get(key) === draft) {
                persistQuickReply(key, draft);
                if (context.workspaceMode === 'incoming') renderIncomingWorkspace();
            }
        }
    }

    async function sendIncomingQuickReply(button) {
        const reader = button.closest('.incoming-gmail-reader');
        const panel = button.closest('[data-incoming-quick-reply]');
        if (!reader || !panel) return;
        const channel = mailChannelFromReader(reader);
        const to = panel.querySelector('[data-quick-reply-to]')?.value?.trim() || '';
        const subject = panel.querySelector('[data-quick-reply-subject]')?.value?.trim() || '';
        const body = panel.querySelector('[data-quick-reply-body]')?.value || '';
        const messageId = panel.querySelector('[data-quick-reply-message-id]')?.value || '';
        const draft = rememberQuickReply(panel);
        if (draft?.sending || draft?.receiptStatus) return;
        if (!to || !body.trim()) {
            actions.toast('Add a recipient and reply text before sending.', 'error');
            return;
        }
        const original = button.textContent;
        button.disabled = true;
        button.textContent = 'Sending...';
        draft.sending = true;
        draft.error = '';
        persistQuickReply(panel.dataset.quickReplyKey, draft);
        panel.querySelectorAll('input,textarea,[data-quick-reply-cancel]').forEach(control => { control.disabled = true; });
        try {
            const result = await actions.api(QUICK_REPLY_PATH, {
                method: 'POST',
                body: {
                    channel,
                    to,
                    subject,
                    body,
                    message_id: messageId,
                    idempotency_key: draft.idempotencyKey,
                    dry_run: false,
                },
            });
            if (!result?.success) throw new Error(result?.error || 'Could not send the reply.');
            if (result.dry_run) {
                draft.error = 'Reply was not sent. The provider returned a dry run.';
                return;
            }
            confirmQuickReply(panel, draft);
        } catch (error) {
            draft.error = error.message || 'Could not send the reply.';
            const receiptStatus = error.data?.receipt_status || error.receipt_status;
            if (['unconfirmed', 'sending'].includes(receiptStatus)) draft.receiptStatus = receiptStatus;
            else if (error.data?.send_attempted !== false && error.status !== 422) {
                draft.receiptStatus = 'unconfirmed';
                draft.error = QUICK_REPLY_UNKNOWN;
            }
            const inlineVisible = context.workspaceMode === 'incoming'
                && Array.from(document.querySelectorAll('[data-incoming-quick-reply]:not(.hidden)')).some(
                    editor => editor.dataset.quickReplyKey === panel.dataset.quickReplyKey && editor.getClientRects().length > 0
                );
            if (!inlineVisible) actions.toast(draft.error, 'error');
        } finally {
            draft.sending = false;
            persistQuickReply(panel.dataset.quickReplyKey, draft);
            button.disabled = false;
            button.textContent = original;
            panel.querySelectorAll('input,textarea,[data-quick-reply-cancel]').forEach(control => { control.disabled = false; });
            // A background refresh may have replaced this exact editor while
            // the send was pending. Render only from retained delivery state.
            if (context.workspaceMode === 'incoming') renderIncomingWorkspace();
        }
    }

    function incomingSourceGlyph(source) {
        const glyphs = { whatsapp: '◫', gmail: '✉', mailshot: '✉', telegram: '✈' };
        return `<span class="proposal-source-icon" aria-hidden="true">${glyphs[String(source || '').toLowerCase()] || '•'}</span>`;
    }

    function incomingInternalToken() {
        return document.querySelector('meta[name="decisionsai-internal-api-token"]')?.content || '';
    }

    function proposalFirstMessage(proposal) {
        const evidence = proposal.source === 'whatsapp' ? proposalSourceChunk(proposal).messages : (proposal.evidence || []);
        const ev = evidence[evidence.length - 1] || evidence[0];
        if (!ev) return '';
        const who = ev.sender_name || ev.sender_address || '';
        return `${who ? who + ': ' : ''}${String(ev.body || '').replace(/\s+/g, ' ').slice(0, 180)}`.trim();
    }

    // Card mirrors Tensology's proposal card: project name top-left, title, source pill
    // top-right (hover shows the exact message), description, then the actions. Clicking
    // the card opens the evidence view with the retained messages and attachments.
    function proposalIsExpired(proposal) {
        const status = String(proposal.stored_status || proposal.status || 'pending').toLowerCase();
        if (!['pending', 'candidate', 'expired'].includes(status)) return false;
        const deadline = Date.parse(proposal.expires_at || '');
        return proposal.is_expired === true || (Number.isFinite(deadline) && Date.now() >= deadline);
    }

    let proposalExpiryTimer = null;
    function scheduleProposalExpiry() {
        clearTimeout(proposalExpiryTimer);
        const deadlines = (state.incomingProposals || []).filter((row) => !proposalIsExpired(row))
            .map((row) => Date.parse(row.expires_at || '')).filter((value) => Number.isFinite(value) && value > Date.now());
        if (deadlines.length) proposalExpiryTimer = setTimeout(() => {
            renderIncomingWorkspace();
        }, Math.min(2_147_483_647, Math.max(1, Math.min(...deadlines) - Date.now() + 1)));
    }

    function proposalNeedsProject(proposal) {
        return proposal?.needs_project === true || !proposal?.project_id;
    }

    const mergeReservationNotice = 'Reserved for a merge. Retry with its original partner.';

    function incomingProposalRowHtml(proposal) {
        const expired = proposalIsExpired(proposal);
        const needsProject = proposalNeedsProject(proposal);
        const reserved = proposal.merge_source_reserved === true;
        // Decisions code-change requests can only start through their Initiative approval key.
        const approvalManaged = proposal.approval_managed === true || proposal.approval_ticket_id != null;
        const source = String(proposal.source_label || proposal.source || '').trim();
        const project = String(proposal.project_name || (proposal.project_id ? `Project ${proposal.project_id}` : '')).trim();
        const origin = proposal.origin === 'tensology' ? 'Synced from Tensology' : 'Detected here';
        const description = String(proposal.description || proposal.rationale || '').trim();
        const proposalId = actions.escapeHtml(proposal.id || '');
        const tooltip = proposalFirstMessage(proposal) || `${origin} · ${source}`;
        const retry = reserved && proposal.merge_retry;
        const linkedThread = proposal.linked_thread || proposal.followup_thread;
        const threadStatus = linkedThread ? `<p class="proposal-desc">${actions.escapeHtml([
            `Thread #${linkedThread.chat_id}`, linkedThread.ticket_key,
            String(linkedThread.status || 'idle').replaceAll('_', ' ')
        ].filter(Boolean).join(' · '))}</p>` : '';
        const push = retry
            ? `<button type="button" class="proposal-btn primary" data-incoming-retry-merge="${proposalId}"${incomingOperation || proposalMutations.size || dismissExpiredBusy ? ' disabled' : ''}>Retry merge</button>`
            : reserved ? '' : approvalManaged
            ? `<button type="button" class="proposal-btn primary" disabled title="${actions.escapeHtml(expired ? 'This proposal expired. It is kept for the record only.' : 'This is a Decisions code change. Approve it in Decisions; Incoming cannot start it.')}">${expired ? 'Expired' : 'Approve in Decisions'}</button>`
            : !needsProject
            ? `<button type="button" class="proposal-btn primary" data-incoming-proposal-thread="${proposalId}"${proposal.thread_link_error ? ' disabled' : ''} title="${actions.escapeHtml(proposal.thread_link_error || (proposal.followup_thread ? 'Append this follow-up to the existing Development thread' : linkedThread ? 'Open the linked Development thread' : 'Creates the thread and hands it to Decisions, like Send to Decisions.'))}">${proposal.followup_thread ? 'Amend thread' : linkedThread ? 'Open thread' : 'Create Thread'}</button>`
            : `<button type="button" class="proposal-btn primary" data-incoming-proposal-confirm="${proposalId}">Confirm project</button>`;
        const dismiss = reserved ? '' : `<button type="button" class="proposal-btn ghost" data-incoming-proposal-dismiss="${proposalId}" title="Dismiss this proposal">Dismiss</button>`;
        const preparing = proposalReadRequest?.key === String(proposal.id);
        const read = `<button type="button" class="proposal-btn ghost${preparing ? ' is-loading' : ''}" data-incoming-proposal-read="${proposalId}" title="Read this proposal aloud"${proposalReadRequest ? ' disabled' : ''}${preparing ? ' aria-busy="true"' : ''}>${preparing ? 'Preparing...' : 'Read to me'}</button>`;
        const projectKey = actions.escapeHtml(String(proposal.project_id || ''));
        return `<article class="proposal-card${expired ? ' proposal-expired' : ''}" data-incoming-proposal-open="${proposalId}" data-proposal-project="${needsProject ? '' : projectKey}" draggable="${!needsProject && !approvalManaged}" tabindex="0" role="button" aria-label="Open evidence for ${actions.escapeHtml(proposal.title || 'proposal')}">
            ${expired ? '<span class="proposal-expired-ribbon">Expired</span>' : ''}
            <div class="proposal-head">
                <p class="proposal-project${needsProject ? ' none' : ''}">${actions.escapeHtml(needsProject ? 'Confirm project' : project)}</p>
                <h3 class="proposal-title">${actions.escapeHtml(proposal.title || 'Proposal')}</h3>
                <span class="proposal-source" title="${actions.escapeHtml(tooltip)}" data-incoming-proposal-open="${proposalId}">${incomingSourceGlyph(proposal.source)}${actions.escapeHtml(source)}</span>
            </div>
            ${description ? `<p class="proposal-desc">${actions.escapeHtml(description)}</p>` : ''}
            ${threadStatus}
            ${proposal.thread_link_error ? `<p class="proposal-desc" role="alert">${actions.escapeHtml(proposal.thread_link_error)}</p>` : ''}
            ${reserved ? `<p class="proposal-desc">${mergeReservationNotice}</p>` : ''}
            <div class="proposal-actions">${push}${dismiss}${read}<span class="proposal-tools"><button type="button" class="proposal-copy" data-incoming-proposal-copy="${proposalId}" title="Copy title and description" aria-label="Copy title and description"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="9" width="13" height="13" rx="2"></rect><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path></svg></button>${needsProject || approvalManaged ? '' : '<span class="proposal-drag" title="Drag onto another proposal on the same project to merge them into one ticket" aria-hidden="true">⠿</span>'}</span></div>
        </article>`;
    }

    let dragProposalId = '';

    function proposalById(proposalId) {
        const modal = el('incoming-proposal-modal');
        const requiredKey = modal?.dataset.proposalId === String(proposalId) ? modal.dataset.reviewKey : '';
        return (state.incomingProposals || []).find(row => String(row.id) === String(proposalId)
            && (!requiredKey || row.review_key === requiredKey)) || null;
    }

    let proposalReviewRequest = 0;

    function clearProposalReview() {
        proposalReviewRequest++;
        closeProposalDetail();
        const status = el('incoming-proposal-review-status');
        status.textContent = '';
        status.classList.add('hidden');
    }

    async function openProposalReview(reviewKey) {
        const request = ++proposalReviewRequest;
        const status = el('incoming-proposal-review-status');
        const current = () => request === proposalReviewRequest && context.workspaceMode === 'incoming'
            && new URLSearchParams(window.location.search).get('proposal_key') === reviewKey;
        const show = (message, focus = false) => {
            status.textContent = message;
            status.classList.toggle('hidden', !message);
            if (focus) status.focus();
        };
        state.incomingFilter = 'proposals';
        state.incomingMobileDetail = false;
        renderIncomingWorkspace();
        if (!/^[a-f0-9]{64}$/.test(reviewKey)) {
            show('This proposal link is invalid.', true);
            return;
        }
        show('Opening linked proposal…');
        try {
            const result = await actions.api(`/workflows/studio/incoming/proposals/review?${new URLSearchParams({ review_key: reviewKey })}`);
            if (!current() || el('incoming-proposal-modal')) return;
            if (result.status === 'thread' && Number.isSafeInteger(result.chat_id) && result.chat_id > 0) {
                show('');
                await actions.loadChat(result.chat_id, { replaceUrl: true });
                return;
            }
            if (result.status === 'proposal' && result.proposal?.review_key === reviewKey) {
                // Wait for the initial list so a late response cannot replace the reviewed snapshot.
                await refreshIncomingData();
                if (!current() || el('incoming-proposal-modal')) return;
                const proposal = result.proposal;
                state.incomingProposals = [proposal, ...state.incomingProposals.filter(row => String(row.id) !== String(proposal.id))];
                renderIncomingWorkspace();
                show('');
                openProposalDetail(proposal.id, { reviewKey });
                return;
            }
            show(result.status === 'unconfirmed'
                ? 'Could not confirm this proposal. Reload the link to try again.'
                : 'This proposal link is no longer available.', true);
        } catch (_) {
            if (current()) show('Could not open this proposal. Reload the link to try again.', true);
        }
    }

    async function copyProposal(proposalId) {
        const proposal = proposalById(proposalId);
        if (!proposal) return;
        const text = [proposal.title || 'Proposal', proposal.description || proposal.rationale || '']
            .map((part) => String(part).trim()).filter(Boolean).join('\n\n');
        try {
            await navigator.clipboard.writeText(text);
            actions.toast('Proposal title and description copied.');
        } catch (_) {
            actions.toast('Could not copy the proposal. Check clipboard permissions and try again.', 'error');
        }
    }

    function syncProposalReadButtons() {
        el('incoming-proposals-list')?.querySelectorAll('[data-incoming-proposal-read]').forEach((button) => {
            const preparing = proposalReadRequest?.key === button.dataset.incomingProposalRead;
            button.disabled = Boolean(proposalReadRequest);
            button.classList.toggle('is-loading', preparing);
            button.setAttribute('aria-busy', String(preparing));
            button.textContent = preparing ? 'Preparing...' : 'Read to me';
        });
    }

    async function readProposalAloud(proposalId, button) {
        const proposal = proposalById(proposalId);
        if (!proposal || proposalReadRequest || proposalMutations.has(String(proposalId))) return;
        const key = String(proposalId);
        const text = [proposal.title, proposal.description || proposal.rationale]
            .map((part) => String(part || '').trim()).filter(Boolean).join('\n\n');
        if (!text) {
            actions.toast('There is nothing to read in this proposal.', 'error');
            return;
        }
        const cached = proposalSpokenText.get(key);
        const controller = new AbortController();
        proposalReadRequest = { key, controller };
        syncProposalReadButtons();
        let timedOut = false;
        const timeout = setTimeout(() => { timedOut = true; controller.abort(); }, 65_000);
        try {
            if (cached?.source === text) {
                const result = await actions.api('/agent-conversations/speak-spoken', { method: 'POST', body: { text: cached.spoken }, signal: controller.signal });
                if (result?.ok !== true) throw new Error('Speech is unavailable. Check that the Oracle is running and try again.');
                return;
            }
            const result = await actions.api('/workflows/studio/incoming/proposals/read', {
                method: 'POST',
                signal: controller.signal,
                body: { text, proposal_id: proposal.id || proposalId, title: proposal.title || '' }
            });
            const spoken = String(result?.spoken_text || '').trim();
            if (result?.success !== true || !spoken) throw new Error(result?.error || 'Could not prepare the spoken version. Please try again.');
            proposalSpokenText.set(key, { source: text, spoken });
        } catch (error) {
            if (controller.signal.aborted && !timedOut) return;
            actions.toast(timedOut ? 'Preparing speech timed out. Please try again.' : error.data?.error || error.message || 'Could not read the proposal.', 'error');
        } finally {
            clearTimeout(timeout);
            proposalReadRequest = null;
            syncProposalReadButtons();
        }
    }

    function showIncomingProgress(title, description) {
        const previousFocus = document.activeElement;
        const previousOverflow = document.body.style.overflow;
        const overlay = document.createElement('div');
        overlay.className = 'proposal-modal-overlay incoming-progress-overlay';
        overlay.innerHTML = `<section class="proposal-modal incoming-progress-modal" role="dialog" aria-modal="true" aria-labelledby="incoming-progress-title" aria-describedby="incoming-progress-description"><header><h3 id="incoming-progress-title"></h3><button type="button" class="proposal-btn ghost" aria-label="Close progress">×</button></header><div class="incoming-progress-body"><p id="incoming-progress-description"></p><progress aria-label="Processing proposals"></progress></div></section>`;
        const closeButton = overlay.querySelector('button');
        const status = el('incoming-operation-status');
        const update = (nextTitle, nextDescription) => {
            incomingOperation = nextTitle;
            overlay.querySelector('h3').textContent = nextTitle;
            overlay.querySelector('p').textContent = nextDescription;
            if (status) { status.textContent = nextTitle; status.classList.remove('hidden'); }
        };
        let closed = false;
        const close = () => {
            if (closed) return;
            closed = true;
            overlay.remove();
            document.body.style.overflow = previousOverflow;
            if (previousFocus?.isConnected) previousFocus.focus({ preventScroll: true });
            else el('incoming-resync')?.focus({ preventScroll: true });
        };
        update(title, description);
        const dismiss = () => { close(); actions.closeProposalReview?.(); };
        if (context.embeddedProposalReview) closeButton.setAttribute('aria-label', 'Return to proposals');
        closeButton.addEventListener('click', dismiss);
        overlay.addEventListener('click', event => { if (event.target === overlay) dismiss(); });
        overlay.addEventListener('keydown', event => {
            if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); dismiss(); }
            if (event.key === 'Tab') { event.preventDefault(); closeButton.focus(); }
        });
        document.body.style.overflow = 'hidden';
        document.body.appendChild(overlay);
        closeButton.focus();
        return { update, finish() { close(); incomingOperation = ''; status?.classList.add('hidden'); } };
    }

    async function mergeProposalCards(targetId, sourceId, retry = null) {
        if (dismissExpiredBusy || proposalMutations.size || incomingOperation) return;
        const first = proposalById(sourceId);
        const second = proposalById(targetId);
        if (!retry && (!first || !second || String(first.id) === String(second.id))) return;
        if (!retry && (proposalNeedsProject(first) || proposalNeedsProject(second) || String(first.project_id) !== String(second.project_id))) {
            actions.toast('Only proposals on the same project can be merged.', 'error');
            return;
        }
        proposalMutations.add(String(sourceId));
        proposalMutations.add(String(targetId));
        const progress = retry
            ? showIncomingProgress('Retrying merge...', 'Recovering the saved proposal and its original sources.')
            : showIncomingProgress('Merging proposals...', 'Combining the requests, source files and transcripts.');
        renderIncomingWorkspace();
        try {
            const result = await actions.api('/workflows/studio/incoming/proposals/merge', {
                method: 'POST',
                body: retry ? { retry } : { first, second }
            });
            if (!result?.chat_id) throw new Error(result?.error || 'The proposals could not be merged.');
            if (result && result.chat_id) {
                const missingFiles = Boolean(result.failed_attachments?.length);
                actions.toast(missingFiles ? proposalThreadToast(result) : 'Merged into one thread.', missingFiles ? 'error' : 'success');
                state.incomingProposals = (state.incomingProposals || []).filter(
                    (row) => String(row.id) !== String(sourceId) && String(row.id) !== String(targetId)
                );
                renderIncomingWorkspace();
                progress.update('Opening thread...', 'The merged request is ready.');
                if (actions.loadChat) await actions.loadChat(Number(result.chat_id));
                else if (actions.openThreadDialog) actions.openThreadDialog(result.chat_id);
            }
        } catch (error) {
            actions.toast(error.data?.error || error.message || 'Could not merge the proposals.', 'error');
        } finally {
            proposalMutations.delete(String(sourceId));
            proposalMutations.delete(String(targetId));
            progress.finish();
            renderIncomingWorkspace();
            if (retry && context.workspaceMode === 'incoming') {
                el('incoming-proposals-list')?.querySelector(`[data-incoming-retry-merge="${CSS.escape(sourceId)}"]`)?.focus();
            }
        }
    }

    async function resumeIncomingMerge(key) {
        const saved = state.incomingPendingMerges.find(row => row.merge_key === key);
        if (!saved || dismissExpiredBusy || proposalMutations.size || incomingOperation) return;
        const progress = showIncomingProgress('Resuming merge...', saved.local_recovery
            ? 'Recovering the saved proposals.' : 'Confirming dismissal of the remaining originals.');
        renderIncomingWorkspace();
        try {
            const endpoint = '/workflows/studio/incoming/proposals/merge';
            const result = await actions.api(saved.local_recovery ? endpoint : `${endpoint}/${Number(saved.chat_id)}/resume`, {
                method: 'POST', body: saved.local_recovery ? { local_recovery: key } : { merge_key: key }
            });
            const chatId = Number(result?.chat_id);
            if (!Number.isSafeInteger(chatId) || chatId <= 0 || (!saved.local_recovery && chatId !== Number(saved.chat_id))) {
                throw new Error('The saved merge could not be confirmed.');
            }
            state.incomingPendingMerges = state.incomingPendingMerges.filter(row => row.merge_key !== key);
            const missingFiles = Boolean(result.failed_attachments?.length);
            actions.toast(missingFiles ? proposalThreadToast(result) : 'Merged into one thread.', missingFiles ? 'error' : 'success');
            if (context.workspaceMode === 'incoming') {
                if (actions.loadChat) await actions.loadChat(Number(result.chat_id));
                else if (actions.openThreadDialog) actions.openThreadDialog(result.chat_id);
            }
        } catch (error) {
            actions.toast(error.data?.error || error.message || 'The merge could not resume.', 'error');
        } finally {
            progress.finish();
            renderIncomingWorkspace();
            if (context.workspaceMode === 'incoming') {
                el('incoming-proposals-list')?.querySelector(`[data-incoming-resume-merge="${CSS.escape(key)}"]`)?.focus();
            }
        }
    }

    function proposalSourceThreadId(proposal, source) {
        const explicit = String(proposal.source_thread_id || proposal.source_conversation?.thread_id || '').trim();
        if (explicit) return explicit;
        const prefix = `local:${source}:`;
        const id = String(proposal.id || '');
        return id.startsWith(prefix) ? id.slice(prefix.length) : '';
    }

    function findProposalConversation(proposal, source, messageIds) {
        const conversations = incomingConversations(source);
        const threadId = proposalSourceThreadId(proposal, source);
        if (threadId) return conversations.find(row => row.threadId === threadId) || null;
        if (!messageIds.length) return null;

        // Legacy proposals may have message IDs without a recorded thread.
        const wanted = new Set(messageIds);
        const matches = conversations.filter(row => row.messages.some(item => wanted.has(String(item.source_message_id || ''))));
        return matches.length === 1 ? matches[0] : null;
    }

    function proposalSourceChunk(proposal) {
        const messageIds = Array.isArray(proposal.message_ids) ? proposal.message_ids.map(String).filter(Boolean) : [];
        const scopedMessages = new Set();
        for (const ref of Array.isArray(proposal.source_scope) ? proposal.source_scope : []) {
            const channel = String(ref?.source || ref?.channel || ref?.source_conversation?.channel || '').toLowerCase();
            const thread = String(ref?.source_thread_id || ref?.source_conversation?.thread_id || '');
            if (!channel || !thread || thread.startsWith('merged:') || !Array.isArray(ref.message_ids)) continue;
            for (const id of ref.message_ids) {
                if (id) scopedMessages.add(JSON.stringify([channel, thread, String(id)]));
            }
        }
        const wanted = new Set(messageIds);
        const source = String(proposal.source || '').toLowerCase();
        const whatsapp = source === 'whatsapp';
        const contextIds = new Set((proposal.source_context_message_ids || []).map(String));
        const evidence = (Array.isArray(proposal.evidence) ? proposal.evidence : []).filter(ev => ev && (ev.id || ev.body || ev.sent_at)
            && (!whatsapp || (wanted.size ? wanted.has(String(ev.id)) : !ev.context_only && !contextIds.has(String(ev.id)))));
        if (evidence.length) {
            const ordered = evidence.slice().sort((a, b) => String(a.sent_at || '').localeCompare(String(b.sent_at || '')));
            return {
                messages: ordered,
                count: ordered.length,
                sourceCount: scopedMessages.size || ordered.length,
                start: ordered[0],
                end: ordered[ordered.length - 1],
                messageIds: ordered.map((ev) => String(ev.id || '')).filter(Boolean),
            };
        }
        const conversation = source && !proposal.source_scope?.length && !proposal.merged_from?.length
            ? findProposalConversation(proposal, source, messageIds) : null;
        const pool = (conversation?.messages || []).filter(item =>
            wanted.size ? wanted.has(String(item.source_message_id || '')) : !whatsapp);

        const matched = pool.map((item) => ({
            id: String(item.source_message_id || ''),
            body: item.text || item.snippet || '',
            sent_at: item.created_at || '',
            sender_name: item.sender || item.conversation_label || '',
            sender_address: item.sender || '',
            direction: item.direction || '',
        }));
        // Keep recorded id order when possible, else chronological.
        if (wanted.size) {
            const rank = new Map(messageIds.map((id, i) => [id, i]));
            matched.sort((a, b) => {
                const ra = rank.has(a.id) ? rank.get(a.id) : 1e9;
                const rb = rank.has(b.id) ? rank.get(b.id) : 1e9;
                if (ra !== rb) return ra - rb;
                return String(a.sent_at || '').localeCompare(String(b.sent_at || ''));
            });
        } else {
            matched.sort((a, b) => String(a.sent_at || '').localeCompare(String(b.sent_at || '')));
        }

        if (!matched.length && (scopedMessages.size || messageIds.length)) {
            return {
                messages: [],
                count: scopedMessages.size || messageIds.length,
                start: null,
                end: null,
                messageIds,
                idsOnly: true,
            };
        }
        return {
            messages: matched,
            count: matched.length || messageIds.length,
            start: matched[0] || null,
            end: matched[matched.length - 1] || null,
            messageIds: matched.map((ev) => ev.id).filter(Boolean).length
                ? matched.map((ev) => ev.id).filter(Boolean)
                : messageIds,
            idsOnly: false,
        };
    }

    function proposalEvidenceHtml(proposal) {
        const chunk = proposalSourceChunk(proposal);
        const merged = Boolean(proposal.source_scope?.length || proposal.merged_from?.length);
        if (!chunk.count && !merged) {
            return '<p class="proposal-empty">No retained source messages for this proposal.</p>';
        }
        const startLabel = chunk.start
            ? `${actions.formatDateTime(chunk.start.sent_at)}${chunk.start.sender_name ? `, ${chunk.start.sender_name}` : ''}`
            : 'start';
        const endLabel = chunk.end
            ? `${actions.formatDateTime(chunk.end.sent_at)}${chunk.end.sender_name ? `, ${chunk.end.sender_name}` : ''}`
            : 'end';
        let summary = '';
        if (chunk.idsOnly) {
            const messages = chunk.count === 1 ? 'the source message' : `the ${chunk.count} source messages`;
            summary = merged
                ? `Open an original conversation to look up ${messages}.`
                : `The text of ${messages} is unavailable.`;
        } else if (chunk.count > 1) {
            summary = `From <strong>${actions.escapeHtml(startLabel)}</strong> to <strong>${actions.escapeHtml(endLabel)}</strong>, ${chunk.count} messages`;
        }
        const jump = proposalSourceControlsHtml('proposal-source-picker', proposal.id);
        const messages = (chunk.messages || []).map((ev) => `<article class="proposal-message" data-source-message-id="${actions.escapeHtml(ev.id || '')}">
            <header><strong>${actions.escapeHtml(ev.sender_name || ev.sender_address || 'Unknown')}</strong><time>${actions.escapeHtml(actions.formatDateTime(ev.sent_at))}</time></header>
            ${ev.body ? `<p>${actions.escapeHtml(ev.body)}</p>` : '<p class="muted">(no text)</p>'}
        </article>`).join('');
        return `<div data-proposal-source-evidence>${summary ? `<p class="proposal-source-summary">${summary}</p>` : ''}${jump}${messages}</div>
            <div data-proposal-source-reader hidden></div>`;
    }

    function proposalSourceControlsHtml(pickerId, proposalId = '') {
        return `<div class="proposal-source-jump"><div class="proposal-source-choice hidden">
            <label for="${pickerId}">${proposalId ? 'Original conversation' : 'Conversation'}</label>
            <select id="${pickerId}" data-proposal-source-choice></select></div>
            <button type="button" class="proposal-btn ghost" data-proposal-jump-source="${actions.escapeHtml(proposalId)}">${proposalId ? 'View in conversation' : 'Open conversation'}</button>
            <p class="proposal-source-status hidden" data-proposal-source-status role="status"></p></div>`;
    }

    function proposalAttachmentUrl(proposal, item) {
        const token = incomingInternalToken();
        if (item.download_error || item.error) return '';
        if (context.embeddedProposalReview) return item.url || '';
        if (item.url) {
            const join = item.url.includes('?') ? '&' : '?';
            return `${item.url}${join}internal_token=${encodeURIComponent(token)}`;
        }
        if (item.id && proposal?.id) {
            return `/api/workflows/studio/incoming/proposals/files/${encodeURIComponent(item.id)}?proposal_id=${encodeURIComponent(proposal.id)}&internal_token=${encodeURIComponent(token)}`;
        }
        if (item.api_path) {
            return `/api/workflows/studio/incoming/proposals/attachment?path=${encodeURIComponent(item.api_path)}&internal_token=${encodeURIComponent(token)}`;
        }
        return '';
    }

    function proposalAttachmentTranscript(proposal, attachment) {
        const direct = stripTranscriptionPrefix(attachment?.transcript || attachment?.caption || '');
        if (direct) return direct;
        const mid = String(attachment?.source_message_id || attachment?.message_id || '').trim();
        const name = String(attachment?.name || '').trim();
        const rows = state.incoming || [];
        const hit = rows.find((item) => {
            if (mid && String(item.source_message_id || '') === mid) return true;
            if (name && String(item.media_filename || '') === name) return true;
            return false;
        });
        if (!hit) return '';
        return stripTranscriptionPrefix(hit.text || hit.snippet || '');
    }

    function proposalTasksHtml(proposal) {
        const items = Array.isArray(proposal.tasks) ? proposal.tasks : [];
        if (!items.length) return '<p class="proposal-empty">No tasks listed.</p>';
        const done = loadProposalTaskDone(proposal);
        const cards = items.map((raw, index) => {
            const task = normalizeProposalTask(raw, index);
            const isDone = done.has(index);
            const details = [];
            if (task.description) {
                details.push(`<p class="proposal-task-description">${actions.escapeHtml(task.description)}</p>`);
            }
            if (task.acceptance) {
                details.push(`<p class="proposal-task-acceptance"><span>Acceptance</span> ${actions.escapeHtml(task.acceptance)}</p>`);
            }
            if (task.estimate) {
                details.push(`<p class="proposal-task-estimate">${actions.escapeHtml(task.estimate)}${/^\d+$/.test(task.estimate) ? ' min' : ''}</p>`);
            }
            const body = details.length
                ? `<div class="proposal-task-body">${details.join('')}</div>`
                : '';
            return `<li class="proposal-task-card${isDone ? ' is-done' : ''}" data-proposal-task-index="${index}">
                <div class="proposal-task-head">
                    <button type="button" class="proposal-task-check" role="checkbox" aria-checked="${isDone ? 'true' : 'false'}" aria-label="${isDone ? 'Mark task not done' : 'Mark task done'}" data-proposal-task-toggle="${index}">
                        <span class="proposal-task-number" aria-hidden="true">${isDone ? '✓' : task.number}</span>
                    </button>
                    <div class="proposal-task-copy">
                        <strong class="proposal-task-title">${actions.escapeHtml(task.title)}</strong>
                    </div>
                </div>
                ${body}
            </li>`;
        }).join('');
        return `<p class="proposal-task-save-status" role="status" aria-live="polite" data-proposal-task-save-status></p><ol class="proposal-task-list" data-proposal-tasks-for="${actions.escapeHtml(String(proposal.id || ''))}">${cards}</ol>`;
    }

    // Proposals have no local file storage yet, so the shared drop zone is shown read-only.
    const PROPOSAL_DROP_ZONE = fileDropZoneHtml('proposal-file-drop', { disabled: true, message: 'Files from the source conversation. They are attached to the thread and its ticket when you accept.' });

    function proposalFilesHtml(proposal) {
        return PROPOSAL_DROP_ZONE + proposalFileListHtml(proposal);
    }

    function proposalFileListHtml(proposal) {
        const items = proposal.attachments || [];
        if (!items.length) return '<p class="proposal-empty">No attachments on this proposal.</p>';
        const images = [];
        const files = [];
        items.forEach((a) => {
            const err = a.download_error || a.error || '';
            if (err) {
                files.push(`<div class="proposal-file-card proposal-file-failed" role="status" title="${actions.escapeHtml(err)}"><div class="proposal-file-card-head"><span class="proposal-file-icon" aria-hidden="true">!</span><div class="proposal-file-meta"><strong>${actions.escapeHtml(proposalAttachmentLabel(a))}</strong><span>${actions.escapeHtml(err)}</span></div></div></div>`);
                return;
            }
            const url = proposalAttachmentUrl(proposal, a);
            const label = proposalAttachmentLabel(a);
            const meta = proposalAttachmentMetaLine(a);
            const caption = a.caption || a.transcript || '';
            const payload = actions.escapeHtml(JSON.stringify({
                url,
                name: label,
                filename: a.name || label,
                mime_type: a.mime_type || '',
                caption,
            }));
            if (!url) {
                files.push(`<div class="proposal-file-card proposal-file-failed" role="status"><div class="proposal-file-card-head"><span class="proposal-file-icon" aria-hidden="true">?</span><div class="proposal-file-meta"><strong title="${actions.escapeHtml(a.name || label)}">${actions.escapeHtml(label)}</strong><span>No download link yet. Open Files again after sync.</span></div></div></div>`);
                return;
            }
            if (isImageAttachment(a) && !context.embeddedProposalReview) {
                images.push(`<button type="button" class="proposal-media" data-file-preview="${payload}" title="${actions.escapeHtml(caption || label)}"><img src="${url}" alt="${actions.escapeHtml(label)}" loading="lazy" /></button>`);
                return;
            }
            if (isAudioAttachment(a) && !context.embeddedProposalReview) {
                const fileName = String(a.name || label || 'audio').trim() || 'audio';
                const sizeOnly = formatAttachmentBytes(a.size);
                const transcript = proposalAttachmentTranscript(proposal, a);
                const transcriptBlock = transcript
                    ? `<details class="proposal-file-transcript"><summary>Transcription</summary><p>${actions.escapeHtml(transcript)}</p></details>`
                    : '';
                files.push(`<div class="proposal-file-card proposal-file-audio">
                    <div class="proposal-file-audio-meta">
                        <strong class="proposal-file-name" title="${actions.escapeHtml(fileName)}">${actions.escapeHtml(fileName)}</strong>
                        ${sizeOnly ? `<span class="proposal-file-size">${actions.escapeHtml(sizeOnly)}</span>` : ''}
                    </div>
                    <audio class="proposal-file-audio-player" controls preload="metadata" src="${actions.escapeHtml(url)}"></audio>
                    ${transcriptBlock}
                </div>`);
                return;
            }
            files.push(`<button type="button" class="proposal-file-card" data-file-preview="${payload}">
                <div class="proposal-file-card-head">
                    <span class="proposal-file-icon" aria-hidden="true">▣</span>
                    <div class="proposal-file-meta">
                        <strong title="${actions.escapeHtml(a.name || label)}">${actions.escapeHtml(label)}</strong>
                        <span>${actions.escapeHtml(meta || 'File')}</span>
                    </div>
                </div>
            </button>`);
        });
        const imageBlock = images.length ? `<div class="proposal-media-grid">${images.join('')}</div>` : '';
        const fileBlock = files.length ? `<div class="proposal-file-list">${files.join('')}</div>` : '';
        return `${imageBlock}${fileBlock}` || '<p class="proposal-empty">No attachments on this proposal.</p>';
    }

    const { closeFilePreview, openFilePreview } = createFilePreviewController({ actions });

    function bindProposalTaskToggles(root, getReviewed, onSaved) {
        if (!root) return;
        const list = root.querySelector('[data-proposal-tasks-for]');
        if (!list) return;
        renderCheckStatus();
        let saving = false;
        const status = root.querySelector('[data-proposal-task-save-status]');
        const apply = (card, index, isDone) => {
            card.classList.toggle('is-done', isDone);
            const button = card.querySelector('[data-proposal-task-toggle]');
            const number = button?.querySelector('.proposal-task-number');
            if (button) {
                button.setAttribute('aria-checked', isDone ? 'true' : 'false');
                button.setAttribute('aria-label', isDone ? 'Mark task not done' : 'Mark task done');
            }
            if (number) number.textContent = isDone ? '✓' : String(index + 1);
        };
        list.querySelectorAll('[data-proposal-task-toggle]').forEach((button) => {
            const activate = async () => {
                if (saving) return;
                const index = Number(button.getAttribute('data-proposal-task-toggle'));
                if (!Number.isFinite(index)) return;
                const card = button.closest('.proposal-task-card');
                if (!card) return;
                const current = getReviewed();
                const restoreFocus = document.activeElement === button;
                const done = loadProposalTaskDone(current);
                if (done.has(index)) done.delete(index);
                else done.add(index);
                saving = true;
                list.setAttribute('aria-busy', 'true');
                list.querySelectorAll('[data-proposal-task-toggle]').forEach((control) => { control.disabled = true; });
                if (status) { status.textContent = 'Saving...'; status.classList.remove('error'); }
                try {
                    const result = await actions.api('/workflows/studio/incoming/proposals/details', {
                        method: 'PUT', body: {
                            proposal_id: current.id,
                            message_ids: current.message_ids || [],
                            expected_updated_at: current.updated_at || '',
                            ...(current.review_key ? { reviewed_proposal: current } : {}),
                            task_completed_indexes: [...done].sort((a, b) => a - b),
                        },
                    });
                    if (!result?.success || !result.proposal) throw new Error(result?.error || 'Could not save task completion.');
                    state.incomingProposals = state.incomingProposals.map((row) => String(row.id) === String(current.id) ? result.proposal : row);
                    onSaved?.(result.proposal);
                    const saved = loadProposalTaskDone(getReviewed());
                    list.querySelectorAll('[data-proposal-task-index]').forEach((node) => {
                        const taskIndex = Number(node.getAttribute('data-proposal-task-index'));
                        apply(node, taskIndex, saved.has(taskIndex));
                    });
                    if (status) status.textContent = 'Saved';
                } catch (error) {
                    if (status) {
                        status.textContent = error.data?.error || error.message || 'Could not save task completion. Try again.';
                        status.classList.add('error');
                    }
                } finally {
                    saving = false;
                    list.setAttribute('aria-busy', 'false');
                    list.querySelectorAll('[data-proposal-task-toggle]').forEach((control) => { control.disabled = false; });
                    if (restoreFocus && button.isConnected && document.activeElement === document.body) button.focus();
                }
            };
            button.addEventListener('click', activate);
            button.addEventListener('keydown', (event) => {
                if (event.key === ' ' || event.key === 'Enter') {
                    event.preventDefault();
                    activate();
                }
            });
        });
    }

    function bindProposalFilePreview(root) {
        root?.querySelectorAll('[data-file-preview]').forEach((node) => {
            node.addEventListener('click', async () => {
                try {
                    const meta = JSON.parse(node.getAttribute('data-file-preview') || '{}');
                    if (context.embeddedProposalReview) {
                        node.disabled = true;
                        const file = await actions.readProposalAttachment(meta.url);
                        if (!node.isConnected) return;
                        node.disabled = false;
                        node.focus({ preventScroll: true });
                        const url = URL.createObjectURL(file);
                        openFilePreview({ ...meta, url, releaseUrl: () => URL.revokeObjectURL(url) });
                    } else openFilePreview(meta);
                } catch (error) {
                    if (context.embeddedProposalReview && node.isConnected) {
                        node.disabled = false;
                        actions.toast(error.message || 'Could not load the attachment.', 'error');
                    }
                }
            });
        });
    }

    async function ensureProposalFilesForUi(proposal) {
        try {
            const result = await actions.api('/workflows/studio/incoming/proposals/files/ensure', {
                method: 'POST',
                body: proposal.review_key ? { review_key: proposal.review_key } : { proposal },
            });
            const attachments = [...(result.attachments || []), ...(result.failures || [])];
            // Keep the source manifest intact for reopening, retrying, and thread handoff.
            // Managed preview records do not contain the original scoped download links.
            return attachments;
        } catch (error) {
            const message = error?.message || String(error);
            return [{ name: 'Attachments', download_error: message }];
        }
    }

    function closeProposalDetail() {
        const overlay = el('incoming-proposal-modal');
        if (overlay) {
            overlay.remove();
            document.body.style.overflow = overlay._previousOverflow || '';
            if (overlay._returnFocus?.isConnected) overlay._returnFocus.focus();
        }
        document.removeEventListener('keydown', onProposalDetailKey);
    }

    function onProposalDetailKey(event) {
        if (event.key === 'Escape') dismissProposalDetail();
    }

    function dismissProposalDetail() {
        closeProposalDetail();
        actions.closeProposalReview?.();
    }



    async function ensureIncomingRowsLoaded() {
        if ((state.incoming || []).length) return state.incoming;
        try {
            await refreshIncomingData({ force: false });
        } catch (_) { /* soft */ }
        return state.incoming || [];
    }

    function refreshProposalSourcePane(overlay, proposal) {
        if (!overlay || !proposal) return null;
        const sourcePane = overlay.querySelector('[data-proposal-pane="source"]');
        const sourceTab = overlay.querySelector('[data-proposal-tab="source"]');
        if (!sourcePane) return null;
        const chunk = proposalSourceChunk(proposal);
        sourcePane.innerHTML = proposalEvidenceHtml(proposal);
        sourcePane.querySelectorAll('[data-proposal-jump-source]').forEach((button) => {
            button.addEventListener('click', () => jumpProposalSource(proposal));
        });
        if (sourceTab) {
            const count = chunk.count || 0;
            sourceTab.innerHTML = `Source${count ? `<span class="proposal-tab-count">${count}</span>` : ''}`;
        }
        return chunk;
    }

    function showProposalSourceReader(button, choice, result) {
        const pane = button.closest('[data-proposal-pane="source"]');
        const reader = pane.querySelector('[data-proposal-source-reader]');
        const evidence = pane.querySelector('[data-proposal-source-evidence]');
        const original = Array.isArray(result?.items)
            ? result.items.filter(item => item?.source_message_id === result.anchor_id) : [];
        if (!result?.source || !result?.thread_id || !result?.anchor_id || original.length !== 1
            || (choice && (result.source_key !== choice.value || result.source !== choice.dataset.source
                || result.thread_id !== choice.dataset.threadId))
            || result.items.some(item => item?.source !== result.source || item?.source_thread_id !== result.thread_id)) {
            throw new Error('The original message could not be confirmed in this conversation.');
        }
        const label = original[0].conversation_label || choice?.textContent || '';
        reader.innerHTML = `<div class="proposal-source-reader-header">
            ${choice ? `<button type="button" class="proposal-btn ghost" data-source-back>${pane.closest('dialog') ? 'Back to conversations' : 'Back to source evidence'}</button>` : ''}
            ${label ? `<h4>${actions.escapeHtml(label)}</h4>` : ''}
        </div>${result.items.map(item => {
            const anchor = item === original[0];
            const text = item.text || item.snippet || item.transcript || '';
            const attachments = (item.attachments || []).map(file => file.filename || file.name).filter(Boolean);
            return `<article class="proposal-message${anchor ? ' proposal-message-original' : ''}"${anchor ? ' tabindex="-1" data-original-message' : ''}>
                ${anchor ? '<strong class="proposal-original-label">Original message</strong>' : ''}
                <header><strong>${actions.escapeHtml(item.from_me ? 'You' : item.sender || 'Unknown sender')}</strong>
                    ${item.created_at ? `<time>${actions.escapeHtml(actions.formatDateTime(item.created_at))}</time>` : ''}</header>
                ${text ? `<p>${actions.escapeHtml(text)}</p>` : '<p class="muted">No message text</p>'}
                ${attachments.length ? `<p>${actions.escapeHtml(attachments.join(', '))}</p>` : ''}
            </article>`;
        }).join('')}`;
        const top = pane.scrollTop;
        reader.querySelector('[data-source-back]')?.addEventListener('click', () => {
            reader.hidden = true;
            reader.replaceChildren();
            evidence.hidden = false;
            pane.scrollTop = top;
            button.focus({ preventScroll: true });
        });
        evidence.hidden = true;
        reader.hidden = false;
        const anchor = reader.querySelector('[data-original-message]');
        anchor.focus({ preventScroll: true });
        anchor.scrollIntoView({ block: 'nearest' });
    }

    async function loadProposalSource(button, read, { embedded = false, active = () => true } = {}) {
        const controls = button?.closest('.proposal-source-jump');
        const picker = controls?.querySelector('[data-proposal-source-choice]');
        const notice = controls?.querySelector('[data-proposal-source-status]');
        if (!button || !picker || !notice || button.disabled) return;
        button.disabled = true;
        picker.disabled = true;
        notice.classList.remove('hidden');
        notice.textContent = 'Opening the original conversation…';
        const isCurrent = () => button.isConnected && active();
        try {
            const result = await read(picker.value);
            if (!isCurrent()) return;
            if (!result?.choices) {
                if (!embedded) {
                    showProposalSourceReader(button, picker.value ? picker.selectedOptions[0] : null, result);
                    notice.classList.add('hidden');
                    picker.disabled = false;
                    button.disabled = false;
                }
                return;
            }
            picker.replaceChildren(new Option('Choose a conversation', ''), ...result.choices.map(choice => {
                const option = new Option(choice.label, choice.key);
                option.dataset.source = choice.source || '';
                option.dataset.threadId = choice.thread_id || '';
                return option;
            }));
            picker.closest('.proposal-source-choice').classList.remove('hidden');
            picker.disabled = false;
            picker.onchange = () => {
                button.disabled = !picker.value;
                notice.classList.add('hidden');
            };
            notice.classList.add('hidden');
            picker.focus();
        } catch (error) {
            if (!isCurrent()) return;
            notice.textContent = error.message || 'Could not open the original conversation.';
            button.disabled = false;
            picker.disabled = false;
            button.focus({ preventScroll: true });
        }
    }

    let submittedSourceDialog;
    function closeSubmittedProposalSource() {
        submittedSourceDialog?.close();
    }

    function openSubmittedProposalSource({ chatId, reviewKey, opener }) {
        closeSubmittedProposalSource();
        const dialog = document.createElement('dialog');
        submittedSourceDialog = dialog;
        dialog.className = 'studio-dialog submitted-proposal-source-dialog';
        dialog.setAttribute('aria-labelledby', 'submitted-proposal-source-title');
        dialog.innerHTML = `<form method="dialog">
            <header><div><h2 id="submitted-proposal-source-title">Original conversation</h2></div>
                <button type="button" class="proposal-btn ghost" data-submitted-source-close>Close</button></header>
            <div class="submitted-proposal-source-body" data-proposal-pane="source">
                <div data-proposal-source-evidence>${proposalSourceControlsHtml('submitted-proposal-source-picker')}</div>
                <div data-proposal-source-reader hidden></div>
            </div>
        </form>`;
        const controller = new AbortController();
        dialog.addEventListener('close', () => {
            controller.abort();
            dialog.remove();
            if (submittedSourceDialog !== dialog) return;
            submittedSourceDialog = null;
            if (opener?.getClientRects().length) opener.focus({ preventScroll: true });
        }, { once: true });
        document.body.appendChild(dialog);
        dialog.querySelector('[data-submitted-source-close]').addEventListener('click', () => dialog.close());
        dialog.showModal();
        const button = dialog.querySelector('[data-proposal-jump-source]');
        const read = () => loadProposalSource(button, sourceKey => {
            const params = new URLSearchParams({ review_key: reviewKey, chat_id: chatId });
            if (sourceKey) params.set('source_key', sourceKey);
            return actions.api(`/workflows/studio/incoming/proposals/source?${params}`, { signal: controller.signal });
        }, { active: () => dialog.open && submittedSourceDialog === dialog });
        button.addEventListener('click', read);
        void read();
    }

    async function jumpProposalSource(proposal) {
        if (context.embeddedProposalReview || proposal.source_scope?.length || proposal.merged_from?.length) {
            const overlay = el('incoming-proposal-modal');
            const button = overlay?.querySelector('[data-proposal-jump-source]');
            const read = async sourceKey => {
                if (context.embeddedProposalReview) return actions.openProposalSource(sourceKey);
                const reviewKey = overlay.dataset.reviewKey;
                if (!reviewKey) throw new Error('Reopen the proposal to check its original conversations.');
                const params = new URLSearchParams({ review_key: reviewKey });
                if (sourceKey) params.set('source_key', sourceKey);
                const result = await actions.api(`/workflows/studio/incoming/proposals/source?${params}`);
                if (overlay.dataset.reviewKey !== reviewKey) {
                    throw new Error('The proposal changed. Reopen it to check its original conversations.');
                }
                return result;
            };
            return loadProposalSource(button, read, { embedded: context.embeddedProposalReview });
        }
        const chunk = proposalSourceChunk(proposal);
        const source = String(proposal.source || '').toLowerCase();
        const selectionKey = source === 'whatsapp' ? 'selectedIncomingConversationKey' : MAIL_CHANNELS[source]?.stateKey;
        const match = selectionKey && findProposalConversation(proposal, source, chunk.messageIds);
        if (!match || state.incomingChannels[source]?.error) {
            const notice = el('incoming-proposal-modal')?.querySelector('[data-proposal-source-status]');
            if (notice) {
                notice.textContent = 'The original conversation is not available in Incoming.';
                notice.classList.remove('hidden');
            }
            return;
        }
        closeProposalDetail();
        state.incomingFilter = source;
        if (source === 'whatsapp') {
            selectIncomingConversation(match.key);
        } else {
            state[selectionKey] = match.key;
            state.incomingMobileDetail = true;
            renderIncomingWorkspace();
        }
        requestAnimationFrame(() => {
            if (context.workspaceMode !== 'incoming' || state.incomingFilter !== source || state[selectionKey] !== match.key) return;
            const reader = el(`incoming-${source}-reader`);
            if (!reader) return;
            const attr = source === 'whatsapp' ? 'data-wa-mid' : 'data-mail-id';
            const exactMessage = chunk.messageIds.map(id => reader.querySelector(`[${attr}="${CSS.escape(id)}"]`)).find(Boolean);
            const target = exactMessage || reader;
            if (!target.hasAttribute('tabindex')) target.tabIndex = -1;
            target.focus({ preventScroll: true });
            if (exactMessage) exactMessage.scrollIntoView({ block: 'center' });
        });
    }

    // Tabbed detail, mirroring Tensology's ticket view (Details / Tasks / Files ...).
    function openProposalDetail(proposalId, { reviewKey = '' } = {}) {
        const proposal = (state.incomingProposals || []).find((row) => String(row.id) === String(proposalId));
        if (!proposal) return;
        let reviewed = proposal;
        closeProposalDetail();
        const source = String(proposal.source_label || proposal.source || '').trim();
        const project = String(proposal.project_name || 'Confirm project').trim();
        const reserved = proposal.merge_source_reserved === true;
        const conversation = proposal.source_conversation || {};
        const tasks = proposal.tasks || [];
        const files = proposal.attachments || [];
        const meta = [
            ['Participant', proposal.participant || conversation.participant_name || conversation.participant_address || ''],
            ['Channel', conversation.channel || source],
            ['Priority', proposal.priority || ''],
            ['Source thread', conversation.thread_id || ''],
        ].filter((row) => row[1]);
        const linkedCandidates = Array.isArray(proposal.candidate_projects);
        const projects = [...(linkedCandidates ? proposal.candidate_projects : (context.projects || []))];
        if (!linkedCandidates && proposal.project_id && !projects.some((p) => Number(p.id) === Number(proposal.project_id))) {
            projects.push({ id: proposal.project_id, name: project });
        }
        const projectOptions = '<option value="">Choose linked project</option>' + projects
            .sort((a, b) => String(a.name).localeCompare(String(b.name)))
            .map((p) => `<option value="${Number(p.id)}"${Number(p.id) === Number(proposal.project_id) ? ' selected' : ''}>${actions.escapeHtml(p.name)}</option>`).join('');
        const details = `${reserved ? `<p class="proposal-modal-desc">${mergeReservationNotice}</p>` : ''}
            ${proposal.followup_thread ? `<p class="proposal-modal-desc">Follow-up to thread #${Number(proposal.followup_thread.chat_id)} · ${actions.escapeHtml(proposal.followup_thread.status || 'idle')}. Appends to the existing investigation.</p>` : ''}
            <div class="proposal-project-field"><label for="proposal-project-select">Project</label>
            <select id="proposal-project-select" aria-describedby="proposal-project-status"${reserved ? ' disabled' : ''}>${projectOptions}</select>
            <span id="proposal-project-status" role="status" aria-live="polite"></span></div>
            <dl class="proposal-modal-meta">${meta.map(([k, v]) => `<div><dt>${actions.escapeHtml(k)}</dt><dd>${actions.escapeHtml(v)}</dd></div>`).join('')}</dl>
            ${proposal.description ? `<p class="proposal-modal-desc">${actions.escapeHtml(proposal.description)}</p>` : ''}
            ${proposal.rationale ? `<p class="proposal-modal-rationale"><span>Why</span> ${actions.escapeHtml(proposal.rationale)}</p>` : ''}`;
        const tasksPane = proposalTasksHtml(proposal);
        const sourceChunk = proposalSourceChunk(proposal);
        const tabs = [['details', 'Details', 0], ['tasks', 'Tasks', tasks.length], ['files', 'Files', files.length], ['source', 'Source', sourceChunk.sourceCount ?? sourceChunk.count]];
        const tabBar = tabs.map(([id, label, count], i) => `<button type="button" role="tab" class="proposal-tab${i === 0 ? ' active' : ''}" aria-selected="${i === 0}" data-proposal-tab="${id}">${label}${count ? `<span class="proposal-tab-count">${count}</span>` : ''}</button>`).join('');
        const pane = (id, html, active) => `<div class="proposal-pane${active ? '' : ' hidden'}" role="tabpanel" data-proposal-pane="${id}">${html}</div>`;
        const overlay = document.createElement('div');
        overlay.className = 'proposal-modal-overlay';
        overlay.id = 'incoming-proposal-modal';
        overlay.dataset.proposalId = String(proposalId);
        overlay.dataset.reviewKey = proposal.review_key || reviewKey;
        overlay.innerHTML = `<div class="proposal-modal" role="dialog" aria-modal="true" aria-label="${actions.escapeHtml(proposal.title || 'Proposal')}">
            <header>
                <div class="proposal-modal-title"><span class="proposal-source">${incomingSourceGlyph(proposal.source)}${actions.escapeHtml(source)}</span><h3>${actions.escapeHtml(proposal.title || 'Proposal')}</h3></div>
                <button type="button" class="proposal-modal-close" aria-label="Close" data-proposal-close>×</button>
            </header>
            <nav class="proposal-tabs" role="tablist">${tabBar}</nav>
            <div class="proposal-modal-body">
                ${pane('details', details, true)}
                ${pane('tasks', tasksPane, false)}
                ${pane('files', proposal.review_key
                    ? PROPOSAL_DROP_ZONE + '<p class="proposal-empty" role="status">Loading attachments…</p>'
                    : proposalFilesHtml(proposal), false)}
                ${pane('source', proposalEvidenceHtml(proposal), false)}
            </div>
            <footer>
                ${proposal.review_key && !context.embeddedProposalReview ? '<p class="proposal-review-copy-status hidden" data-proposal-copy-status role="status"></p><button type="button" class="proposal-btn ghost proposal-copy-review" data-proposal-copy-review>Copy review link</button>' : ''}
                <button type="button" class="proposal-btn ghost" data-proposal-close>Close</button>
                <button type="button" class="proposal-btn primary" data-proposal-thread="${actions.escapeHtml(proposal.id || '')}"${reserved || proposalNeedsProject(proposal) || proposal.thread_link_error ? ' disabled' : ''}>${proposal.followup_thread ? 'Amend thread' : proposal.linked_thread ? 'Open thread' : 'Create Thread'}</button>
            </footer>
        </div>`;
        document.body.appendChild(overlay);
        bindProposalFilePreview(overlay);
        bindProposalTaskToggles(overlay, () => reviewed, (updated) => {
            reviewed = { ...reviewed, id: updated.id, review_key: updated.review_key || reviewed.review_key,
                updated_at: updated.updated_at, task_completed_indexes: updated.task_completed_indexes };
            proposalId = updated.id;
            overlay.dataset.proposalId = String(proposalId);
            if (overlay.dataset.reviewKey && updated.review_key) overlay.dataset.reviewKey = updated.review_key;
            renderIncomingWorkspace();
            overlay._returnFocus = [...(el('incoming-proposals-list')?.querySelectorAll('.proposal-card') || [])]
                .find((node) => node.dataset.incomingProposalOpen === String(proposalId)) || overlay._returnFocus;
        });
        overlay.querySelectorAll('[data-proposal-jump-source]').forEach((button) => {
            button.addEventListener('click', () => jumpProposalSource(reviewed));
        });
        const filesPane = overlay.querySelector('[data-proposal-pane="files"]');
        const filesTab = overlay.querySelector('[data-proposal-tab="files"]');
        if (filesPane && !proposal.review_key && !(proposal.attachments || []).some((item) => item.url || item.id || item.download_error || item.error)) {
            filesPane.innerHTML = '<p class="proposal-empty">Loading attachments…</p>';
        }
        ensureProposalFilesForUi(proposal).then((attachments) => {
            if (!filesPane?.isConnected) return;
            filesPane.innerHTML = proposalFilesHtml({ ...proposal, attachments });
            bindProposalFilePreview(filesPane);
            if (filesTab) {
                const count = attachments.length;
                filesTab.innerHTML = `Files${count ? `<span class="proposal-tab-count">${count}</span>` : ''}`;
            }
        });
        if (!context.embeddedProposalReview) ensureIncomingRowsLoaded().then(() => {
            if (!overlay.isConnected) return;
            refreshProposalSourcePane(overlay, reviewed);
        });
        const projectSelect = overlay.querySelector('#proposal-project-select');
        const projectStatus = overlay.querySelector('#proposal-project-status');
        const threadButton = overlay.querySelector('[data-proposal-thread]');
        projectSelect.addEventListener('change', async () => {
            const current = reviewed;
            const selectedId = Number(projectSelect.value);
            if (!selectedId) { projectSelect.value = String(current.project_id || ''); return; }
            if (Array.isArray(current.candidate_projects) && !current.candidate_projects.some((item) => Number(item.id) === selectedId)) {
                projectSelect.value = String(current.project_id || '');
                projectStatus.textContent = 'Choose one of this source\'s linked projects.';
                projectStatus.classList.add('error');
                return;
            }
            projectSelect.disabled = true;
            threadButton.disabled = true;
            projectStatus.textContent = 'Saving...';
            projectStatus.classList.remove('error');
            try {
                const result = await actions.api('/workflows/studio/incoming/proposals/project', {
                    method: 'PUT', body: { proposal_id: proposalId, project_id: selectedId,
                        message_ids: current.message_ids || [], expected_updated_at: current.updated_at || '',
                        ...(current.review_key ? { reviewed_proposal: current } : {}) }
                });
                if (!result?.success || !result.proposal) throw new Error(result?.error || 'Could not save the project.');
                const updated = result.proposal;
                reviewed = { ...reviewed, id: updated.id, review_key: updated.review_key || reviewed.review_key,
                    updated_at: updated.updated_at, project_id: updated.project_id,
                    project_name: updated.project_name, needs_project: updated.needs_project,
                    can_push_to_thread: updated.can_push_to_thread };
                state.incomingProposals = state.incomingProposals.map((row) => String(row.id) === String(proposalId) ? result.proposal : row);
                proposalId = result.proposal.id;
                overlay.dataset.proposalId = String(proposalId);
                if (overlay.dataset.reviewKey && result.proposal.review_key) overlay.dataset.reviewKey = result.proposal.review_key;
                threadButton.dataset.proposalThread = String(proposalId);
                projectSelect.value = String(result.proposal.project_id);
                projectStatus.textContent = 'Saved';
                renderIncomingWorkspace();
                overlay._returnFocus = [...(el('incoming-proposals-list')?.querySelectorAll('.proposal-card') || [])]
                    .find((node) => node.dataset.incomingProposalOpen === String(proposalId)) || overlay._returnFocus;
            } catch (error) {
                projectSelect.value = String(current.project_id || '');
                projectStatus.textContent = error.data?.error || error.message || 'Could not save the project. Try again.';
                projectStatus.classList.add('error');
            } finally {
                projectSelect.disabled = false;
                threadButton.disabled = proposalNeedsProject(reviewed);
                projectSelect.focus();
            }
        });
        const previousFocus = document.activeElement;
        overlay.addEventListener('keydown', (event) => {
            if (event.key !== 'Tab') return;
            const controls = [...overlay.querySelectorAll('button:not(:disabled), select:not(:disabled)')].filter((n) => n.getClientRects().length);
            const first = controls[0], last = controls[controls.length - 1];
            if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
            if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
        });
        overlay._returnFocus = previousFocus;
        overlay._previousOverflow = document.body.style.overflow;
        document.body.style.overflow = 'hidden';
        projectSelect.focus();
        overlay.addEventListener('mousedown', (event) => { if (event.target === overlay) dismissProposalDetail(); });
        overlay.querySelectorAll('[data-proposal-close]').forEach((b) => b.addEventListener('click', dismissProposalDetail));
        overlay.querySelector('[data-proposal-copy-review]')?.addEventListener('click', async () => {
            const notice = overlay.querySelector('[data-proposal-copy-status]');
            const show = (message) => {
                notice.textContent = message;
                notice.classList.remove('hidden');
            };
            const current = reviewed;
            if (!current?.review_key) {
                show('The proposal changed. Reopen it to copy its review link.');
                return;
            }
            const url = new URL('/development/incoming/', window.location.origin);
            url.searchParams.set('proposal_key', current.review_key);
            try {
                await navigator.clipboard.writeText(url.href);
                show('Development review link copied.');
            } catch (_) {
                show('Could not copy the review link. Check clipboard permissions and try again.');
            }
        });
        overlay.querySelectorAll('[data-proposal-tab]').forEach((button) => button.addEventListener('click', () => {
            overlay.querySelectorAll('[data-proposal-tab]').forEach((b) => { b.classList.toggle('active', b === button); b.setAttribute('aria-selected', String(b === button)); });
            overlay.querySelectorAll('[data-proposal-pane]').forEach((p) => p.classList.toggle('hidden', p.dataset.proposalPane !== button.dataset.proposalTab));
            if (button.dataset.proposalTab === 'source' && !context.embeddedProposalReview) {
                const current = reviewed;
                ensureIncomingRowsLoaded().then(() => {
                    if (!overlay.isConnected) return;
                    refreshProposalSourcePane(overlay, current);
                });
            }
        }));
        overlay.querySelectorAll('[data-proposal-thread]').forEach((b) => b.addEventListener('click', () => {
            closeProposalDetail();
            pushProposalToThread(proposalId, b, reviewed);
        }));
        document.addEventListener('keydown', onProposalDetailKey);
    }

    async function dismissProposal(proposalId, button, { bulk = false } = {}) {
        if ((!bulk && dismissExpiredBusy) || proposalMutations.has(String(proposalId))) return false;
        const proposal = (state.incomingProposals || []).find((row) => String(row.id) === String(proposalId));
        if (!proposal) return false;
        proposalMutations.add(String(proposalId));
        button.disabled = true;
        const index = (state.incomingProposals || []).indexOf(proposal);
        try {
            const result = await actions.api('/workflows/studio/incoming/proposals/dismiss', { method: 'POST', body: { proposal } });
            if (result?.success === false || result?.dismissed === false) throw new Error(result?.error || 'Could not dismiss the proposal.');
            ++incomingLoadSeq;
            state.incomingLoad = null;
            setResyncBusy(false);
            state.incomingProposals = (state.incomingProposals || []).filter((row) => String(row.id) !== String(proposalId));
            renderIncomingWorkspace();
            const key = result?.key || (result?.receipt_keys || [])[0];
            if (key) {
                rememberDismissed(key, { proposal, index });
                if (!bulk) showUndoSnackbar({ key, proposal, index, upstream: Boolean(result?.upstream_dismissed) });
            }
            if (!el('incoming-dismissed-panel')?.classList.contains('hidden')) loadDismissedList();
            return true;
        } catch (error) {
            if (!bulk) actions.toast(error.message || 'Could not dismiss the proposal.', 'error');
            button.disabled = false;
            return false;
        } finally {
            proposalMutations.delete(String(proposalId));
            if (!bulk) renderIncomingWorkspace();
        }
    }

    async function dismissExpiredProposals() {
        if (dismissExpiredBusy || proposalMutations.size) return;
        const targets = (state.incomingProposals || []).filter(row => !row.merge_source_reserved && proposalIsExpired(row)).map(row => String(row.id));
        if (!targets.length) return;
        dismissExpiredBusy = true;
        ++incomingLoadSeq;
        state.incomingLoad = null;
        setResyncBusy(false);
        renderIncomingWorkspace();
        let dismissed = 0;
        try {
            for (const id of targets) {
                if (await dismissProposal(id, el('incoming-dismiss-expired'), { bulk: true })) dismissed++;
            }
            const failed = targets.length - dismissed;
            actions.toast(`Dismissed ${dismissed} expired proposal${dismissed === 1 ? '' : 's'}.${failed ? ` ${failed} could not be dismissed.` : ''}`, failed ? 'error' : 'success');
        } finally {
            dismissExpiredBusy = false;
            renderIncomingWorkspace();
            if (!el('incoming-dismissed-panel')?.classList.contains('hidden')) loadDismissedList();
        }
    }

    // Undo for dismissals: one snackbar at a time; older dismissals stay reachable
    // through "Recently dismissed". Rows kept in dismissed.js so Undo restores position.
    const {
        rememberDismissed,
        hasLocallyRestored,
        showUndoSnackbar,
        loadDismissedList,
        toggleDismissedPanel,
    } = createDismissedController({
        state,
        actions,
        el,
        isBusy: () => dismissExpiredBusy,
        renderIncomingWorkspace: () => renderIncomingWorkspace(),
        refreshIncomingData: (options) => refreshIncomingData(options),
    });

    async function pushProposalToThread(proposalId, button, reviewed = null) {
        if (button?.disabled || dismissExpiredBusy || proposalMutations.size) return;
        const proposal = reviewed || proposalById(proposalId);
        if (!proposal) return;
        if (proposal.thread_link_error) {
            actions.toast(proposal.thread_link_error, 'error');
            return;
        }
        if (Number.isSafeInteger(proposal.linked_thread?.chat_id) && proposal.linked_thread.chat_id > 0) {
            closeProposalDetail();
            await actions.loadChat(proposal.linked_thread.chat_id);
            return;
        }
        const reviewKey = proposal.review_key || '';
        if (proposalNeedsProject(proposal)) {
            openProposalDetail(proposalId);
            return;
        }
        const original = button.textContent;
        proposalMutations.add(String(proposalId));
        button.disabled = true;
        button.textContent = 'Preparing...';
        const progress = showIncomingProgress('Preparing thread...', 'Preparing source files and transcribing audio or video before the first run. If transcription fails, the thread will still be submitted.');
        let receivedResponse = false;
        try {
            const result = await actions.api('/workflows/studio/incoming/proposals/thread', {
                method: 'POST',
                body: reviewKey ? { proposal, review_key: reviewKey } : { proposal }
            });
            receivedResponse = true;
            if (!result?.chat_id) throw new Error(result?.error || 'The proposal thread could not be created.');
            if (result && result.chat_id) {
                ++incomingLoadSeq;
                state.incomingLoad = null;
                setResyncBusy(false);
                // The proposal is actioned (and cleared on Tensology) — drop it from the list.
                state.incomingProposals = (state.incomingProposals || []).filter(row => String(row.id) !== String(proposalId)
                    || (reviewKey && row.review_key !== reviewKey));
                renderIncomingWorkspace();
                progress.update('Opening thread...', 'Loading Development.');
                await actions.loadChat(Number(result.chat_id));
                actions.toast(proposalThreadToast(result), (result.failed_attachments || []).length ? 'error' : 'success');
                await actions.refreshShell({ preserveConversation: true });
            }
        } catch (error) {
            const message = !receivedResponse && error instanceof TypeError
                ? 'Connection interrupted. Retry to open the proposal thread.'
                : error.data?.error || error.message || 'Could not open the proposal thread.';
            actions.toast(message, 'error');
            if (error.data?.code === 'proposal_review_changed' && !context.embeddedProposalReview) {
                state.incomingLoadedAt = 0;
                void refreshIncomingData();
            }
        } finally {
            proposalMutations.delete(String(proposalId));
            progress.finish();
            button.disabled = false;
            button.textContent = original;
            renderIncomingWorkspace();
        }
    }

    function incomingProposalCount() {
        return state.incomingProposals.length + state.incomingPendingMerges.length;
    }

    function renderIncomingWorkspace() {
        const renderStarted = performance.now();
        let patchStats = { inserted: 0, updated: 0, removed: 0 };
        // Keep navigation aligned after dismiss, restore, merge and thread creation.
        const sidebarCount = el('sidebar-incoming-count');
        if (sidebarCount) sidebarCount.textContent = String(incomingProposalCount());
        document.querySelectorAll('[data-incoming-quick-reply]').forEach(rememberQuickReply);
        scheduleProposalExpiry();
        const list = el('incoming-whatsapp-list-content');
        if (!list) return;
        const operationStatus = el('incoming-operation-status');
        if (operationStatus) { operationStatus.textContent = incomingOperation; operationStatus.classList.toggle('hidden', !incomingOperation); }
        el('incoming-workspace').classList.toggle('incoming-detail-open', state.incomingMobileDetail);
        document.querySelectorAll('[data-incoming-filter]').forEach((button) => {
            const selected = button.dataset.incomingFilter === state.incomingFilter;
            button.classList.toggle('active', selected);
            button.setAttribute('aria-selected', String(selected));
            button.setAttribute('tabindex', selected ? '0' : '-1');
        });
        const whatsappConversations = incomingConversations('whatsapp');
        const gmailConversations = incomingConversations('gmail');
        const mailshotConversations = incomingConversations('mailshot');
        el('incoming-whatsapp-count').textContent = String(incomingConversations('whatsapp').length);
        el('incoming-gmail-count').textContent = String(gmailConversations.length);
        el('incoming-mailshot-count').textContent = String(mailshotConversations.length);
        el('incoming-panel-whatsapp').classList.toggle('hidden', state.incomingFilter !== 'whatsapp');
        el('incoming-panel-gmail').classList.toggle('hidden', state.incomingFilter !== 'gmail');
        el('incoming-panel-mailshot').classList.toggle('hidden', state.incomingFilter !== 'mailshot');
        const proposalsPanel = el('incoming-panel-proposals');
        if (proposalsPanel) proposalsPanel.classList.toggle('hidden', state.incomingFilter !== 'proposals');
        const proactivePanel = el('incoming-panel-proactive');
        if (proactivePanel) proactivePanel.classList.toggle('hidden', state.incomingFilter !== 'proactive');
        proactive.render();
        const proposalsCount = el('incoming-proposals-count');
        if (proposalsCount) proposalsCount.textContent = String(incomingProposalCount());
        const syncStatus = el('incoming-proposal-sync-status');
        if (syncStatus) {
            const sync = state.incomingProposalSync;
            const conflicts = Array.isArray(sync?.conflicts) ? sync.conflicts : [];
            const incomplete = sync?.state === 'partial' || conflicts.length > 0;
            const changes = sync?.state === 'complete' ? [
                sync.uploaded > 0 ? `${sync.uploaded} proposal${sync.uploaded === 1 ? '' : 's'} sent to Tensology.` : '',
                sync.updated > 0 ? `${sync.updated} proposal${sync.updated === 1 ? '' : 's'} updated in Tensology.` : '',
            ].filter(Boolean).join(' ') : '';
            syncStatus.classList.toggle('error', incomplete);
            syncStatus.textContent = !sync?.state ? '' : sync.state === 'pending'
                ? 'Checking proposal synchronization...'
                : incomplete
                  ? ['Synchronization incomplete.', sync.error || '', conflicts.length ? `${conflicts.length} proposal${conflicts.length === 1 ? '' : 's'} could not be synchronized.` : '', conflicts[0]?.reason || ''].filter(Boolean).join(' ')
                  : changes;
            syncStatus.classList.toggle('hidden', !syncStatus.textContent);
        }
        const dismissExpiredButton = el('incoming-dismiss-expired');
        if (dismissExpiredButton) {
            dismissExpiredButton.disabled = dismissExpiredBusy || proposalMutations.size > 0
                || !(state.incomingProposals || []).some(row => !row.merge_source_reserved && proposalIsExpired(row));
            dismissExpiredButton.textContent = dismissExpiredBusy ? 'Dismissing...' : 'Dismiss expired';
            dismissExpiredButton.setAttribute('aria-busy', String(dismissExpiredBusy));
        }
        const proposalsList = el('incoming-proposals-list');
        if (proposalsList) {
            const merges = state.incomingPendingMerges;
            const hasProposals = state.incomingProposals.length + merges.length > 0;
            const loading = state.incomingProposalsLoading;
            proposalsList.classList.toggle('proposal-cards-status', !hasProposals || !!state.incomingProposalsError);
            proposalsList.setAttribute('aria-busy', loading ? 'true' : 'false');
            proposalsList.innerHTML = loading && !hasProposals
                ? (window.DecisionsUI?.loaderHtml ? window.DecisionsUI.loaderHtml('Loading proposals...') : '<div class="dui-loader" role="status"><span class="dui-spinner dui-spinner--lg" aria-hidden="true"></span><span class="dui-loader__label">Loading proposals...</span></div>')
                : state.incomingProposalsError
                  ? `<div class="proposal-list-status" role="status">${actions.escapeHtml(state.incomingProposalsError)}</div>`
                  : hasProposals
                    ? [...(state.incomingProposals || [])].sort(compareIncomingProposalsNewestFirst).map(incomingProposalRowHtml).join('')
                    : '<div class="proposal-list-status" role="status">No proposals waiting for review.</div>';
            proposalsList.insertAdjacentHTML('afterbegin', merges.map(row => `<article class="proposal-card">
                <div class="proposal-head">
                    <p class="proposal-project">${actions.escapeHtml(row.project_name || '')}</p>
                    <h3 class="proposal-title">${actions.escapeHtml(row.title || 'Merged proposal')}</h3>
                </div>
                <p class="proposal-desc">${row.local_recovery ? 'Merge interrupted before the thread was saved.' : 'Waiting for dismissal confirmation.'}</p>
                <div class="proposal-actions">
                    <button type="button" class="proposal-btn primary" data-incoming-resume-merge="${actions.escapeHtml(row.merge_key)}"
                        ${dismissExpiredBusy || incomingOperation || proposalMutations.size ? 'disabled' : ''}>Resume merge</button>
                </div>
            </article>`).join(''));
            proposalsList.querySelectorAll('[data-incoming-resume-merge]').forEach(button =>
                button.addEventListener('click', () => resumeIncomingMerge(button.dataset.incomingResumeMerge)));
            proposalsList.querySelectorAll('[data-incoming-retry-merge]').forEach(button =>
                button.addEventListener('click', () => {
                    const sourceId = button.dataset.incomingRetryMerge;
                    const retry = proposalById(sourceId)?.merge_retry;
                    const partnerId = retry?.original_ids.find(id => `tensology:${id}` !== sourceId);
                    if (partnerId) mergeProposalCards(`tensology:${partnerId}`, sourceId, retry);
                }));
            proposalsList.querySelectorAll('[data-incoming-proposal-thread]').forEach((button) =>
                button.addEventListener('click', () => pushProposalToThread(button.dataset.incomingProposalThread, button))
            );
            proposalsList.querySelectorAll('[data-incoming-proposal-confirm]').forEach((button) =>
                button.addEventListener('click', (event) => {
                    event.stopPropagation();
                    openProposalDetail(button.dataset.incomingProposalConfirm);
                })
            );
            proposalsList.querySelectorAll('[data-incoming-proposal-dismiss]').forEach((button) =>
                button.addEventListener('click', () => dismissProposal(button.dataset.incomingProposalDismiss, button))
            );
            if (dismissExpiredBusy || incomingOperation) proposalsList.querySelectorAll('[data-incoming-proposal-thread],[data-incoming-proposal-dismiss]').forEach(button => { button.disabled = true; });
            proposalsList.querySelectorAll('[data-incoming-proposal-copy]').forEach((button) =>
                button.addEventListener('click', () => copyProposal(button.dataset.incomingProposalCopy))
            );
            proposalsList.querySelectorAll('[data-incoming-proposal-read]').forEach((button) =>
                button.addEventListener('click', () => readProposalAloud(button.dataset.incomingProposalRead, button))
            );
            proposalsList.querySelectorAll('[data-incoming-proposal-open]').forEach((node) =>
                node.addEventListener('click', (event) => {
                    if (event.target.closest('[data-incoming-retry-merge],[data-incoming-proposal-thread],[data-incoming-proposal-confirm],[data-incoming-proposal-dismiss],[data-incoming-proposal-copy],[data-incoming-proposal-read]')) return;
                    openProposalDetail(node.dataset.incomingProposalOpen);
                })
            );
            proposalsList.querySelectorAll('.proposal-card[data-incoming-proposal-open]').forEach((node) =>
                node.addEventListener('keydown', (event) => {
                    if (event.target !== node) return;
                    if (event.key === 'Enter' || event.key === ' ') {
                        event.preventDefault();
                        openProposalDetail(node.dataset.incomingProposalOpen);
                    }
                })
            );
            // Drag one proposal onto another on the same project to merge them.
            proposalsList.querySelectorAll('.proposal-card[data-proposal-project]').forEach((node) => {
                node.addEventListener('dragstart', (event) => {
                    if (proposalMutations.size || incomingOperation || proposalNeedsProject(proposalById(node.dataset.incomingProposalOpen))) { event.preventDefault(); return; }
                    dragProposalId = node.dataset.incomingProposalOpen || '';
                    if (event.dataTransfer) {
                        event.dataTransfer.effectAllowed = 'move';
                        try { event.dataTransfer.setData('text/plain', dragProposalId); } catch (_) { /* ignore */ }
                    }
                    node.classList.add('dragging');
                });
                node.addEventListener('dragend', () => {
                    node.classList.remove('dragging');
                    proposalsList.querySelectorAll('.proposal-card.drop-target').forEach((n) => n.classList.remove('drop-target'));
                });
                node.addEventListener('dragover', (event) => {
                    const source = proposalById(dragProposalId);
                    if (!source || !source.project_id || String(source.project_id) !== String(node.dataset.proposalProject)) return;
                    event.preventDefault();
                    if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
                    node.classList.add('drop-target');
                });
                node.addEventListener('dragleave', () => node.classList.remove('drop-target'));
                node.addEventListener('drop', (event) => {
                    event.preventDefault();
                    node.classList.remove('drop-target');
                    const sourceId = dragProposalId || (event.dataTransfer ? event.dataTransfer.getData('text/plain') : '');
                    if (sourceId && sourceId !== node.dataset.incomingProposalOpen) {
                        mergeProposalCards(node.dataset.incomingProposalOpen, sourceId);
                    }
                });
            });
        }
        if (whatsappConversations.length && !whatsappConversations.some((conversation) => conversation.key === state.selectedIncomingConversationKey)) {
            state.selectedIncomingConversationKey =
                whatsappConversations.find((conversation) => conversation.links.length)?.key || whatsappConversations[0]?.key || '';
        }
        const whatsappLimit = Math.max(20, Number(state.incomingWhatsAppLimit || 80));
        const shownWhatsApp = whatsappConversations.slice(0, whatsappLimit);
        const linkedConversations = shownWhatsApp.filter((conversation) => conversation.links.length);
        const otherConversations = shownWhatsApp.filter((conversation) => !conversation.links.length);
        const whatsappMore = whatsappConversations.length > shownWhatsApp.length
            ? `<button type="button" class="incoming-show-more" data-incoming-show-more="whatsapp">Show more (${whatsappConversations.length - shownWhatsApp.length} remaining)</button>`
            : '';
        const refreshWarning = state.incomingError
            ? `<div class="incoming-channel-error" role="status"><p>${actions.escapeHtml(state.incomingError)}</p></div>`
            : '';
        const whatsappHtml = `<div class="incoming-patch-list" data-patch-key="whatsapp-list">${refreshWarning}${whatsappConversations.length
              ? `${linkedConversations.map(incomingConversationRowHtml).join('')}${otherConversations.length ? `<section class="incoming-channel-section other" data-patch-key="other-conversations"><header><h2>Other conversations</h2><small>${otherConversations.length}</small></header><div>${otherConversations.map(incomingConversationRowHtml).join('')}</div></section>` : ''}${whatsappMore}`
              : refreshWarning ? '' : '<div class="development-empty">No WhatsApp conversations are available.</div>'}</div>`;
        Object.assign(patchStats, patchChildren(list, whatsappHtml));
        list.querySelectorAll('[data-incoming-conversation]').forEach((button) => {
            if (button.dataset.incomingRowBound === '1') return;
            button.dataset.incomingRowBound = '1';
            button.addEventListener('click', () => {
                selectIncomingConversation(button.dataset.incomingConversation);
            });
            button.addEventListener('contextmenu', (event) => {
                event.preventDefault();
                openIncomingLinkDialog(button.dataset.incomingConversation || '');
            });
        });
        const whatsappMoreButton = list.querySelector('[data-incoming-show-more="whatsapp"]');
        if (whatsappMoreButton && whatsappMoreButton.dataset.incomingShowMoreBound !== '1') {
            whatsappMoreButton.dataset.incomingShowMoreBound = '1';
            whatsappMoreButton.addEventListener('click', () => {
                state.incomingWhatsAppLimit = whatsappLimit + 80;
                renderIncomingWorkspace();
            });
        }
        bindIncomingActions(list);
        const selectedWhatsApp = whatsappConversations.find((conversation) => conversation.key === state.selectedIncomingConversationKey) || null;
        paintWhatsAppReader(selectedWhatsApp);

        if (gmailConversations.length && !gmailConversations.some((conversation) => conversation.key === state.selectedGmailThreadKey)) {
            state.selectedGmailThreadKey = gmailConversations[0]?.key || '';
        }
        const gmailList = el('incoming-gmail-list-content');
        const gmailStatus = state.incomingChannels.gmail || {};
        const managedGmail = gmailStatus.authority === 'tensology';
        const gmailLimit = Math.max(20, Number(state.incomingGmailLimit || 80));
        const shownGmail = gmailConversations.slice(0, gmailLimit);
        const gmailRows = shownGmail
            .map(conversation => mailThreadButtonHtml(conversation, state.selectedGmailThreadKey, 'data-incoming-gmail-thread'))
            .join('');
        const gmailMore = gmailConversations.length > shownGmail.length
            ? `<button type="button" class="incoming-show-more" data-incoming-show-more="gmail">Show more (${gmailConversations.length - shownGmail.length} remaining)</button>`
            : '';
        const gmailWarning = !gmailStatus.error ? '' : managedGmail
            ? `<div class="incoming-channel-error" role="status"><strong>Gmail sync paused</strong><p>${actions.escapeHtml(gmailStatus.error)}</p></div>`
            : `<div class="incoming-channel-error"><strong>${gmailStatus.connected ? 'Reconnect Gmail' : 'Connect Gmail'}</strong><p>${actions.escapeHtml(gmailStatus.error)}</p><button type="button" data-google-reconnect>${gmailStatus.connected ? 'Reconnect Google' : 'Connect Google'}</button></div>`;
        const gmailHtml = `<div class="incoming-patch-list" data-patch-key="gmail-list">${refreshWarning}${gmailWarning}${gmailRows}${gmailMore}${gmailRows || refreshWarning || gmailWarning ? '' : '<div class="development-empty">No Gmail inbox threads are available.</div>'}</div>`;
        Object.assign(patchStats, patchChildren(gmailList, gmailHtml));
        gmailList.querySelectorAll('[data-incoming-gmail-thread]').forEach(button => bindMailThread(button, 'gmail'));
        gmailList.querySelectorAll('[data-google-reconnect]').forEach((button) => {
            if (button.dataset.reconnectBound === '1') return;
            button.dataset.reconnectBound = '1';
            button.addEventListener('click', reconnectGoogleFromIncoming);
        });
        const gmailMoreButton = gmailList.querySelector('[data-incoming-show-more="gmail"]');
        if (gmailMoreButton && gmailMoreButton.dataset.incomingShowMoreBound !== '1') {
            gmailMoreButton.dataset.incomingShowMoreBound = '1';
            gmailMoreButton.addEventListener('click', () => {
                state.incomingGmailLimit = gmailLimit + 80;
                renderIncomingWorkspace();
            });
        }
        const selectedGmailThread = gmailConversations.find((conversation) => conversation.key === state.selectedGmailThreadKey) || null;
        el('incoming-gmail-reader').innerHTML = gmailStatus.error && !selectedGmailThread
            ? `<div class="incoming-reader-empty"><strong>Gmail is not available</strong><p>${managedGmail ? 'Check Gmail sync in Tensology.' : 'Reconnect the account to open and read inbox threads here.'}</p></div>`
            : gmailReaderHtml(selectedGmailThread);
        bindIncomingActions(el('incoming-gmail-reader'));

        const mailshotStatus = state.incomingChannels.mailshot || {};
        const mailshotTab = el('incoming-folder-mailshot');
        mailshotTab.classList.remove('hidden');
        if (mailshotConversations.length && !mailshotConversations.some((conversation) => conversation.key === state.selectedMailshotThreadKey)) {
            state.selectedMailshotThreadKey = mailshotConversations[0]?.key || '';
        }
        const mailshotList = el('incoming-mailshot-list-content');
        const mailshotSettings = mailshotStatus.error_code !== 'refresh_failed'
            ? '<a href="/settings#advanced">Open Settings</a>' : '';
        const mailshotLimit = Math.max(20, Number(state.incomingMailshotLimit || 80));
        const shownMailshot = mailshotConversations.slice(0, mailshotLimit);
        const mailshotRows = shownMailshot.map((conversation) => mailThreadButtonHtml(conversation, state.selectedMailshotThreadKey, 'data-incoming-mailshot-thread')).join('');
        const mailshotMore = mailshotConversations.length > shownMailshot.length
            ? `<button type="button" class="incoming-show-more" data-incoming-show-more="mailshot">Show more (${mailshotConversations.length - shownMailshot.length} remaining)</button>`
            : '';
        const mailshotHtml = `<div class="incoming-patch-list" data-patch-key="mailshot-list">${refreshWarning}${mailshotStatus.error
            ? `<div class="incoming-channel-error"><strong>Mailshot needs attention</strong><p>${actions.escapeHtml(mailshotStatus.error)}</p>${mailshotSettings}</div>`
            : mailshotRows + mailshotMore}${ !mailshotStatus.error && !mailshotConversations.length && !refreshWarning ? '<div class="development-empty">No Tensology Mailshot messages are available.</div>' : ''}</div>`;
        Object.assign(patchStats, patchChildren(mailshotList, mailshotHtml));
        mailshotList.querySelectorAll('[data-incoming-mailshot-thread]').forEach(button => bindMailThread(button, 'mailshot'));
        const mailshotMoreButton = mailshotList.querySelector('[data-incoming-show-more="mailshot"]');
        if (mailshotMoreButton && mailshotMoreButton.dataset.incomingShowMoreBound !== '1') {
            mailshotMoreButton.dataset.incomingShowMoreBound = '1';
            mailshotMoreButton.addEventListener('click', () => {
                state.incomingMailshotLimit = mailshotLimit + 80;
                renderIncomingWorkspace();
            });
        }
        const selectedMailshotThread = mailshotConversations.find((conversation) => conversation.key === state.selectedMailshotThreadKey) || null;
        el('incoming-mailshot-reader').innerHTML = selectedMailshotThread && !mailshotStatus.error
            ? gmailReaderHtml(selectedMailshotThread) : '';
        bindIncomingActions(el('incoming-mailshot-reader'));
        syncIncomingUrl({ replace: true });
        recordRender('incoming.workspace', {
            durationMs: performance.now() - renderStarted,
            patch: true,
            ...patchStats,
            filter: state.incomingFilter,
        });
    }

    const pendingUnlinks = new Set();

    function updateWhatsAppLink(linkId, replacement) {
        channelLoadSeq++;
        state.incomingLinks = state.incomingLinks.filter(row => row.source !== 'whatsapp' || Number(row.id) !== linkId);
        if (replacement) state.incomingLinks.push(replacement);
        for (const item of state.incoming) {
            if (item.source !== 'whatsapp') continue;
            const matches = replacement && item.source_thread_id === replacement.source_thread_id;
            const previous = item.links ?? (item.link_id ? [{
                id: item.link_id, board_id: item.board_id, board_name: item.board_name, auto_snapshot: item.auto_snapshot,
            }] : []);
            const links = previous.filter(row => Number(row.id) !== linkId);
            if (!matches && links.length === previous.length && Number(item.link_id) !== linkId) continue;
            if (matches) links.unshift(replacement);
            item.links = links;
            item.link_id = links[0]?.id || null;
            item.board_id = links[0]?.board_id || null;
            item.board_name = links[0]?.board_name || '';
            item.auto_snapshot = Boolean(links[0]?.auto_snapshot);
            item.can_snapshot = Boolean(links.length && !item.processed);
        }
    }

    function openIncomingLinkDialog(conversationKey) {
        const conversation = incomingConversations('whatsapp').find((row) => row.key === conversationKey);
        if (!conversation) return;
        state.incomingLinkConversationKey = conversation.key;
        el('incoming-link-error').textContent = '';
        el('incoming-link-error').classList.add('hidden');
        el('incoming-link-title').textContent = conversation.label;
        el('incoming-link-summary').textContent = conversation.links.length
            ? 'Link another project board, or remove one of the current links.'
            : 'Link this person or group when the conversation belongs to active work.';
        el('incoming-current-links').innerHTML = conversation.links.length
            ? conversation.links
                  .map(
                      (link) =>
                          `<div><span>${actions.escapeHtml(link.board_name || 'Board')}</span><label class="incoming-link-auto"><input type="checkbox" data-incoming-auto="${Number(link.id)}" data-board-id="${Number(link.board_id)}"${link.auto_snapshot ? ' checked' : ''}><span>Auto snapshot</span></label><button type="button" data-incoming-unlink="${Number(link.id)}" data-board-id="${Number(link.board_id)}" aria-label="Unlink ${actions.escapeHtml(link.board_name || 'board')}"${pendingUnlinks.has(Number(link.id)) ? ' disabled' : ''}>Remove</button></div>`
                  )
                  .join('')
            : '<small>Not linked to a board.</small>';
        el('incoming-current-links')
            .querySelectorAll('[data-incoming-unlink]')
            .forEach((button) =>
                button.addEventListener('click', () => {
                    unlinkIncomingChannel(Number(button.dataset.boardId), Number(button.dataset.incomingUnlink), button);
                })
            );
        el('incoming-current-links')
            .querySelectorAll('[data-incoming-auto]')
            .forEach((input) =>
                input.addEventListener('change', async () => {
                    await toggleIncomingAutoSnapshot(Number(input.dataset.boardId), Number(input.dataset.incomingAuto), input.checked);
                })
            );
        el('incoming-link-auto').checked = false;
        const linkedBoardIds = new Set(conversation.links.map((link) => Number(link.board_id)));
        const options = context.boards.filter((board) => board.provider === 'decisions' && !linkedBoardIds.has(Number(board.local_id || board.id)));
        el('incoming-link-board').innerHTML =
            '<option value="">Choose board</option>' +
            options.map((board) => `<option value="${Number(board.local_id || board.id)}">${actions.escapeHtml(board.name || 'Board')}</option>`).join('');
        if (!el('incoming-link-dialog').open) el('incoming-link-dialog').showModal();
    }

    async function linkIncomingConversation() {
        const conversation = incomingConversations('whatsapp').find((row) => row.key === state.incomingLinkConversationKey);
        const boardId = Number(el('incoming-link-board')?.value || 0);
        const board = context.boards.find(row => row.provider === 'decisions' && Number(row.local_id || row.id) === boardId);
        if (!conversation || !board) {
            actions.toast('Choose a board first.', 'error');
            return;
        }
        const submit = el('incoming-link-form').querySelector('[type="submit"]');
        if (submit.disabled) return;
        submit.disabled = true;
        const autoSnapshot = el('incoming-link-auto').checked;
        try {
            const result = await actions.api(`/tickets/boards/${boardId}/whatsapp-links`, {
                method: 'POST',
                body: {
                    phone_jid: conversation.threadId,
                    contact_name: conversation.label,
                    auto_snapshot: autoSnapshot
                }
            });
            const id = Number(result.id);
            if (!result.success || !id) throw new Error(result.error || 'The board link could not be confirmed.');
            if (result.synced === false) actions.toast('Saved locally. Connect Tensology to synchronize this change.', 'info');
            updateWhatsAppLink(id, {
                id, board_id: boardId, board_name: board.name, auto_snapshot: autoSnapshot,
                source: 'whatsapp', source_thread_id: conversation.threadId, label: conversation.label,
            });
            el('incoming-link-dialog').close('saved');
            renderIncomingWorkspace();
            el('incoming-whatsapp-list-content').querySelector(
                `[data-incoming-conversation="${CSS.escape(conversation.key)}"]`
            )?.focus({ preventScroll: true });
        } catch (error) {
            const status = el('incoming-link-error');
            status.textContent = error.message || 'Could not link the WhatsApp conversation.';
            status.classList.remove('hidden');
        } finally {
            submit.disabled = false;
        }
    }

    async function reconnectGoogleFromIncoming(event) {
        const button = event?.currentTarget;
        if (button) button.disabled = true;
        try {
            const returnTo = '/development/incoming/';
            const result = await actions.api(`/advanced/google/oauth-url?return_to=${encodeURIComponent(returnTo)}`);
            if (result.needs_config) {
                window.location.href = `/settings?subtab=connect&provider=google&return_to=${encodeURIComponent(returnTo)}#thirdparty`;
                return;
            }
            if (!result.url) throw new Error(result.error || 'Could not start Google reconnect.');
            window.location.href = result.url;
        } catch (error) {
            if (button) button.disabled = false;
            actions.toast(error.message || 'Could not start Google reconnect.', 'error');
        }
    }

    async function snapshotIncomingWhatsApp(boardId, linkId, button) {
        if (button?.disabled) return;
        const originalLabel = button?.textContent || 'Create snapshot';
        const card = button?.closest('.incoming-whatsapp-reader');
        if (button) {
            button.disabled = true;
            button.setAttribute('aria-busy', 'true');
            button.textContent = 'Creating snapshot...';
        }
        card?.classList.add('snapshot-creating');
        const progressTimer = window.setTimeout(() => {
            if (button?.isConnected) button.textContent = 'Copying messages and attachments...';
        }, 6000);
        try {
            const result = await actions.api(`/tickets/boards/${boardId}/whatsapp-snapshot-ticket`, {
                method: 'POST',
                body: { link_id: linkId, since_hours: 48 }
            });
            const messageCount = Number(result.message_count || 0);
            if (result.thread_pending) {
                actions.toast(
                    `Snapshot ticket created from ${messageCount} message${messageCount === 1 ? '' : 's'}, but its thread could not be opened. The ticket is safe on the board.`,
                    'error'
                );
            } else {
                actions.toast(`Snapshot ticket created from ${messageCount} message${messageCount === 1 ? '' : 's'}.`);
            }
            if (result.chat_id) {
                await actions.loadChat(Number(result.chat_id));
                context.attachments = (result.attachments || []).map((item) => ({
                    key: `file:${item.path}`,
                    label: item.name || 'Attachment',
                    text: `Attached local file: ${item.path}\nMIME type: ${item.mime_type || 'application/octet-stream'}\nUse this file as input to the requested work.`,
                    reference: item.path,
                    source: 'file',
                    kind: 'file',
                    mime_type: item.mime_type || 'application/octet-stream',
                    size: Number(item.size || 0),
                    sourceLabel: String(item.mime_type || '').startsWith('image/') ? 'Image' : 'File'
                }));
                el('task-prompt').value = result.prepared_prompt || '';
                actions.resizePrompt();
                actions.renderAttachments();
                el('task-prompt').focus();
                actions.refreshShell({ preserveConversation: true }).catch(() => {});
            } else {
                await actions.refreshShell({ preserveConversation: true });
            }
        } catch (error) {
            actions.toast(error.message || 'Could not create the WhatsApp snapshot ticket.', 'error');
        } finally {
            window.clearTimeout(progressTimer);
            if (button?.isConnected) {
                button.disabled = false;
                button.removeAttribute('aria-busy');
                button.textContent = originalLabel;
            }
            card?.classList.remove('snapshot-creating');
        }
    }

    async function createIncomingTicket(button) {
        if (button?.disabled) return;
        const item = state.incoming.find((row) => row.key === button?.dataset.incomingKey);
        if (!item) return;
        const actionScope = button.closest('[data-incoming-conversation], .incoming-gmail-reader');
        const boardId = Number(item.board_id || actionScope?.querySelector('[data-incoming-board]')?.value || 0);
        const board = context.boards.find((row) => Number(row.local_id || row.id) === boardId);
        if (!boardId || !board) {
            actions.toast('Choose a board before creating a ticket.', 'error');
            actionScope?.querySelector('[data-incoming-board]')?.focus();
            return;
        }
        const originalLabel = button.textContent;
        button.disabled = true;
        button.setAttribute('aria-busy', 'true');
        button.textContent = 'Creating ticket...';
        try {
            const isGmail = String(item.source || '').toLowerCase() === 'gmail';
            const result = await actions.api(
                isGmail ? '/workflows/incoming/gmail/ingest' : '/workflows/intake/ingest',
                {
                method: 'POST',
                body: isGmail
                    ? {
                        subject: item.subject || item.conversation_label || '',
                        text: item.text || item.snippet || 'Incoming Gmail message',
                        source_thread_id: item.source_thread_id || '',
                        source_message_id: item.source_message_id || '',
                        sender: item.sender || '',
                        board_hint: board?.name || '',
                        project_hint: board?.name || '',
                        force_ticket: true
                    }
                    : {
                    source: item.source,
                    user_text: `Create a ticket: ${item.subject || item.conversation_label || ''}\n\n${item.text || item.snippet || 'Incoming request'}`,
                    source_user_id: item.sender || '',
                    source_thread_id: item.source_thread_id || '',
                    source_message_id: item.source_message_id || '',
                    board_hint: board?.name || '',
                    project_hint: board?.name || '',
                    metadata: {
                        board_id: boardId || undefined,
                        project_id: board?.project_id || undefined,
                        subject: item.subject || item.conversation_label || '',
                        email_provider: item.source,
                        email_sender: item.sender || ''
                    }
                }
            });
            if (!result.decision?.ticket_id) throw new Error(result.decision?.response_text || 'The ticket could not be created.');
            item.ticket_id = result.decision.ticket_id;
            item.board_id = result.decision.board_id || boardId;
            actions.toast(result.decision?.response_text || 'Incoming request was sent to the orchestrator.');
            renderIncomingWorkspace();
            await actions.refreshShell({ preserveConversation: true });
        } catch (error) {
            actions.toast(error.message || 'Could not create a ticket from the incoming message.', 'error');
        } finally {
            button.disabled = false;
            button.removeAttribute('aria-busy');
            button.textContent = originalLabel;
        }
    }

    async function resolveIncomingEvent(eventId, action) {
        try {
            await actions.api(`/workflows/intake/inbox/${eventId}/action`, {
                method: 'POST',
                body: { action }
            });
            await actions.refreshShell({ preserveConversation: true });
        } catch (error) {
            actions.toast(error.message || 'Could not update the incoming item.', 'error');
        }
    }

    async function openIncomingTicket(boardId, ticketId) {
        const board = context.boards.find((row) => Number(row.local_id || row.id) === Number(boardId));
        if (!board) return;
        await actions.openBoardKanban(board.key);
        await actions.loadBoardTickets(board.key);
        const ticket = (context.boardTickets[board.key] || []).find((row) => Number(row.id) === Number(ticketId));
        if (ticket) actions.openKanbanTicketDialog(ticket.key);
    }

    async function toggleIncomingAutoSnapshot(boardId, linkId, enabled) {
        try {
            await actions.api(`/tickets/boards/${boardId}/whatsapp-links/${linkId}`, {
                method: 'PATCH',
                body: { auto_snapshot: enabled }
            });
            await refreshIncomingData({ force: true });
            actions.toast(enabled ? 'Automatic snapshots enabled.' : 'Automatic snapshots turned off.');
        } catch (error) {
            actions.toast(error.message || 'Could not update automatic snapshots.', 'error');
            const conversation = incomingConversations('whatsapp').find((row) => row.key === state.incomingLinkConversationKey);
            if (conversation) openIncomingLinkDialog(conversation.key);
        }
    }

    async function unlinkIncomingChannel(boardId, linkId, button) {
        if (pendingUnlinks.has(linkId)) return false;
        const key = state.incomingLinkConversationKey;
        const dialog = el('incoming-link-dialog');
        const isCurrentDialog = () => dialog.open && state.incomingLinkConversationKey === key;
        const errorNode = el('incoming-link-error');
        errorNode.textContent = '';
        errorNode.classList.add('hidden');
        pendingUnlinks.add(linkId);
        if (button) button.disabled = true;
        try {
            const result = await actions.api(`/tickets/boards/${boardId}/whatsapp-links/${linkId}`, {
                method: 'DELETE'
            });
            if (!result.success) throw new Error(result.error || 'The unlink could not be confirmed.');
            if (result.synced === false) actions.toast('Saved locally. Connect Tensology to synchronize this change.', 'info');
        } catch (error) {
            if (error.status !== 404 || error.data?.detail !== 'Link not found') {
                const message = error.message || 'Could not unlink the channel.';
                if (isCurrentDialog()) {
                    errorNode.textContent = message;
                    errorNode.classList.remove('hidden');
                    const retry = dialog.querySelector(`[data-incoming-unlink="${linkId}"]`);
                    if (retry) {
                        retry.disabled = false;
                        retry.focus();
                    }
                } else {
                    actions.toast(message, 'error');
                }
                return false;
            }
        } finally {
            pendingUnlinks.delete(linkId);
        }
        updateWhatsAppLink(linkId);
        renderIncomingWorkspace();
        if (isCurrentDialog()) {
            const conversation = incomingConversations('whatsapp').find(row => row.key === key);
            if (conversation?.links.length) {
                openIncomingLinkDialog(key);
                (el('incoming-current-links').querySelector('button:not(:disabled)') || el('incoming-link-board')).focus();
            } else {
                dialog.close('unlinked');
                const row = el('incoming-whatsapp-list-content').querySelector(
                    `[data-incoming-conversation="${CSS.escape(key)}"]`
                );
                (row || el('incoming-folder-whatsapp')).focus({ preventScroll: true });
            }
        }
        return true;
    }

    // Push updates: /api/ws topic "incoming" sends {type: "incoming_message", channel, message_id}. No polling.
    const seenPushedMessages = new Set();
    let incomingSocket = null;
    let incomingSocketRetry = null;
    let incomingPushTimer = null;
    let incomingSocketDelay = 2000;

    function incomingItemKey(item) {
        return String(item?.key || `${item?.source || ''}:${item?.database_id || item?.source_message_id || item?.id || ''}`);
    }

    // req 2026-10-22: pushed messages are patched into the existing DOM (rows replaced or prepended,
    // reader bubbles appended, de-duplicated by id). Nothing re-renders the workspace and scroll is kept.
    const MAIL_CHANNELS = {
        gmail: { list: 'incoming-gmail-list', reader: 'incoming-gmail-reader', attr: 'data-incoming-gmail-thread', dataKey: 'incomingGmailThread', stateKey: 'selectedGmailThreadKey' },
        mailshot: { list: 'incoming-mailshot-list', reader: 'incoming-mailshot-reader', attr: 'data-incoming-mailshot-thread', dataKey: 'incomingMailshotThread', stateKey: 'selectedMailshotThreadKey' }
    };

    function htmlToNode(html) {
        const template = document.createElement('template');
        template.innerHTML = html.trim();
        return template.content.firstElementChild;
    }

    function mailMessageHtml(item) {
        return mailMessageCardHtml(item);
    }

    function appendMessagesInPlace(container, items, toHtml) {
        if (!container || !items.length) return;
        const nearBottom = container.scrollHeight - container.scrollTop - container.clientHeight < 40;
        const top = container.scrollTop;
        items.forEach((item) => {
            const key = incomingItemKey(item);
            if (container.querySelector(`[data-incoming-msg="${CSS.escape(key)}"]`)) return;
            const node = htmlToNode(toHtml(item));
            if (node) container.appendChild(node);
        });
        container.scrollTop = nearBottom ? container.scrollHeight : top;
    }

    function upsertRow(list, selector, html, bind) {
        if (!list) return;
        const listTop = list.scrollTop;
        const node = htmlToNode(html);
        if (!node) return;
        const existing = list.querySelector(selector);
        if (existing) existing.replaceWith(node);
        else {
            const firstRow = list.querySelector('[data-incoming-conversation], .incoming-gmail-thread');
            if (firstRow) firstRow.parentElement.insertBefore(node, firstRow);
            else {
                list.querySelectorAll('.development-empty, .incoming-reader-empty').forEach((empty) => empty.remove());
                (list.querySelector('[data-incoming-list-content]') || list).appendChild(node);
            }
        }
        bind(node);
        list.scrollTop = listTop;
    }

    function patchIncomingInPlace(fresh) {
        const freshKeys = new Set(fresh.map(incomingItemKey));
        const isFresh = (item) => freshKeys.has(incomingItemKey(item));
        const oldestFirst = (items) => items.filter(isFresh).slice().reverse();
        ['whatsapp', 'gmail', 'mailshot'].forEach((source) => {
            const conversations = incomingConversations(source);
            const count = el(`incoming-${source}-count`);
            if (count) count.textContent = String(conversations.length);
            conversations
                .filter((conversation) => conversation.messages.some(isFresh))
                .forEach((conversation) => {
                    if (source === 'whatsapp') {
                        upsertRow(el('incoming-list'), `[data-incoming-conversation="${CSS.escape(conversation.key)}"]`, incomingConversationRowHtml(conversation), (row) => {
                            row.addEventListener('click', () => {
                                selectIncomingConversation(row.dataset.incomingConversation);
                            });
                            row.addEventListener('contextmenu', (event) => {
                                event.preventDefault();
                                openIncomingLinkDialog(row.dataset.incomingConversation || '');
                            });
                            bindIncomingActions(row);
                        });
                        if (conversation.key === state.selectedIncomingConversationKey) {
                            appendMessagesInPlace(el('incoming-whatsapp-reader')?.querySelector('.incoming-whatsapp-messages'), oldestFirst(conversation.messages), (item) => whatsappMessageBubbleHtml(item, conversation));
                            bindWhatsAppVoiceButtons(el('incoming-whatsapp-reader'), conversation);
                        }
                        return;
                    }
                    const config = MAIL_CHANNELS[source];
                    upsertRow(el(config.list), `[${config.attr}="${CSS.escape(conversation.key)}"]`, mailThreadButtonHtml(conversation, state[config.stateKey], config.attr), (row) => bindMailThread(row, source));
                    if (conversation.key === state[config.stateKey]) {
                        appendMessagesInPlace(el(config.reader)?.querySelector('.incoming-gmail-messages'), oldestFirst(conversation.messages), mailMessageHtml);
                    }
                });
        });
    }

    async function applyPushedIncoming() {
        try {
            const channelSeq = channelLoadSeq;
            const data = await actions.api('/workflows/studio/incoming?limit=150');
            if (channelSeq !== channelLoadSeq) return;
            const known = new Set((state.incoming || []).map(incomingItemKey));
            const seen = new Set();
            const fresh = (data.items || []).filter((item) => {
                const key = incomingItemKey(item);
                if (known.has(key) || seen.has(key)) return false;
                seen.add(key);
                return true;
            });
            if (!fresh.length) return;
            state.incoming = [...fresh, ...(state.incoming || [])];
            state.incomingLinks = data.links || state.incomingLinks;
            state.incomingChannels = data.channels || state.incomingChannels;
            state.incomingLoadedAt = Date.now();
            if (context.workspaceMode === 'incoming') patchIncomingInPlace(fresh);
        } catch (_error) {
            /* Keep the current view; the next pushed message retries. */
        }
    }

    function removeProposalByRequest(requestId) {
        if (requestId == null || requestId === '') return false;
        const before = state.incomingProposals || [];
        const next = before.filter((row) => {
            const id = String(row.id || '');
            if (id === String(requestId)) return false;
            if (id === `tensology:${requestId}`) return false;
            return true;
        });
        if (next.length === before.length) return false;
        state.incomingProposals = next;
        actions.renderSidebar();
        if (context.workspaceMode === 'incoming') renderIncomingWorkspace();
        return true;
    }

    function handleIncomingPush(message) {
        if (message?.type === 'proposal_changed' || message?.type === 'development_changed') {
            const status = String(message.status || '').toLowerCase();
            // Dismiss / thread creation already updated server cache surgically —
            // drop the card locally and skip a full Tensology refetch.
            if (status === 'restored') {
                // Our own Undo already re-inserted the row; others reconcile softly.
                if (hasLocallyRestored()) return;
                state.incomingLoadedAt = 0;
                if (context.workspaceMode === 'incoming') refreshIncomingData();
                return;
            }
            if (['dismissed', 'created', 'started', 'sent_to_decisions', 'approved'].includes(status)) {
                removeProposalByRequest(message.request_id);
                if (message.type === 'development_changed') {
                    actions.refreshShell({ preserveConversation: true, background: true });
                }
                return;
            }
            if (['proposal_sync', 'reconciled', 'proposal_updated'].includes(status)) {
                clearTimeout(incomingPushTimer);
                incomingPushTimer = setTimeout(() => {
                    state.incomingLoadedAt = 0;
                    // A reconciliation result is already in the server cache.
                    // Forcing triage here would start another reconciliation.
                    if (context.workspaceMode === 'incoming') refreshIncomingData();
                }, 250);
                return;
            }
            clearTimeout(incomingPushTimer);
            incomingPushTimer = setTimeout(() => {
                state.incomingLoadedAt = 0;
                actions.refreshShell({ preserveConversation: true, background: true });
                // New proposals invalidate the server cache; force rebuild once.
                if (context.workspaceMode === 'incoming') refreshIncomingData({ force: true });
            }, 250);
            return;
        }
        if (message?.type !== 'incoming_message') return;
        const id = `${message.channel || ''}:${message.message_id ?? ''}`;
        if (message.message_id != null && seenPushedMessages.has(id)) return;
        seenPushedMessages.add(id);
        clearTimeout(incomingPushTimer);
        incomingPushTimer = setTimeout(applyPushedIncoming, 250);
    }

    function connectIncomingPush() {
        if (incomingSocket && incomingSocket.readyState <= WebSocket.OPEN) return;
        const token = document.querySelector('meta[name="decisionsai-internal-api-token"]')?.content || '';
        const query = new URLSearchParams();
        if (token) query.set('internal_token', token);
        const socket = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/ws?${query}`);
        incomingSocket = socket;
        socket.onopen = () => {
            incomingSocketDelay = 2000;
            socket.send(JSON.stringify({ subscribe_topic: 'incoming' }));
            // Reconcile from the server list cache; Resync remains the forced rebuild.
            state.incomingLoadedAt = 0;
            if (context.workspaceMode === 'incoming') refreshIncomingData();
            actions.refreshShell({ preserveConversation: true, background: true });
        };
        socket.onmessage = (event) => {
            try {
                handleIncomingPush(JSON.parse(event.data));
            } catch (_) {
                /* ignore malformed frames */
            }
        };
        socket.onclose = () => {
            if (incomingSocket !== socket) return;
            incomingSocket = null;
            clearTimeout(incomingSocketRetry);
            incomingSocketRetry = setTimeout(connectIncomingPush, incomingSocketDelay);
            incomingSocketDelay = Math.min(incomingSocketDelay * 2, 60000);
        };
    }

    // 2026-10-22 resync: latest-wins loader. A forced refresh supersedes an in-flight one; stale responses are dropped.
    let incomingLoadSeq = 0;
    let channelLoadSeq = 0;
    let channelResyncBusy = false;

    function paintIncomingChannels(data) {
        state.incoming = data.items || [];
        state.incomingLinks = data.links || [];
        state.incomingChannels = data.channels || {};
        state.incomingError = '';
        // 2026-11-11 stale-error: a channel that now loads cleanly drops its earlier Resync error line.
        ['gmail', 'mailshot'].forEach((source) => {
            const line = el(`incoming-${source}-resync-status`);
            if (line?.classList.contains('error') && !state.incomingChannels[source]?.error) {
                line.classList.remove('error');
                line.textContent = '';
            }
        });
        actions.renderSidebar();
        if (context.workspaceMode === 'incoming') renderIncomingWorkspace();
    }

    async function resyncIncomingChannel(button) {
        if (channelResyncBusy) return;
        channelResyncBusy = true;
        channelLoadSeq++;
        const source = button.dataset.incomingChannelResync;
        const whatsapp = source === 'whatsapp';
        const managedGmail = source === 'gmail' && state.incomingChannels.gmail?.authority === 'tensology';
        const name = whatsapp ? 'WhatsApp' : source === 'mailshot' ? 'Mailshot' : 'Gmail';
        const label = button.querySelector('strong');
        const status = el(`incoming-${source}-resync-status`);
        status.textContent = '';
        status.classList.remove('error');
        const controls = document.querySelectorAll('[data-incoming-channel-resync]');
        controls.forEach(control => { control.disabled = true; });
        button.classList.add('loading');
        button.setAttribute('aria-busy', 'true');
        label.textContent = 'Syncing...';
        try {
            const sync = whatsapp ? await actions.api('/tickets/whatsapp/sync', { method: 'POST' }) : null;
            if (managedGmail) {
                const result = await actions.api('/workflows/studio/incoming/check', {
                    method: 'POST', body: { sources: ['gmail'] },
                });
                if (!result.queued?.includes('gmail')) {
                    throw new Error(result.failed?.gmail || 'Tensology could not queue Gmail sync.');
                }
            }
            const channelSeq = channelLoadSeq;
            const data = await actions.api('/workflows/studio/incoming?limit=150', { cache: 'no-store' });
            if (channelSeq !== channelLoadSeq) return;
            // Paint first so the lists reflect this response even when Gmail reports an error.
            paintIncomingChannels(data);
            if (managedGmail) {
                status.textContent = 'Gmail sync requested in Tensology.';
                return;
            }
            if (source === 'gmail' && data.channels?.gmail?.error) {
                if (data.channels.gmail.authority === 'tensology') return;
                throw new Error(data.channels.gmail.error);
            }
            state.incomingLoadedAt = Date.now();
            if (source === 'mailshot' && data.channels?.mailshot?.error) return;
            const issue = sync?.warning || sync?.error;
            status.classList.toggle('error', Boolean(issue));
            status.textContent = issue || `${name} conversations refreshed.`;
        } catch (error) {
            status.classList.add('error');
            status.textContent = error.data?.warning || error.message || `Could not resync ${name}. Try again.`;
        } finally {
            channelResyncBusy = false;
            controls.forEach(control => { control.disabled = false; });
            button.classList.remove('loading');
            button.removeAttribute('aria-busy');
            label.textContent = 'Resync';
        }
    }

    function setResyncBusy(busy) {
        state.incomingProposalsLoading = busy;
        el('incoming-proposals-list')?.setAttribute('aria-busy', busy ? 'true' : 'false');
        if (busy && !(state.incomingProposals || []).length && context.workspaceMode === 'incoming') renderIncomingWorkspace();
        const button = el('incoming-resync');
        if (!button) return;
        button.disabled = busy || manualCheckBusy;
        button.classList.toggle('loading', busy);
        button.setAttribute('aria-busy', busy ? 'true' : 'false');
        const label = button.querySelector('strong');
        if (label) label.textContent = busy ? 'Scanning...' : 'Scan now';
    }
    async function reviewLocalProposals(event) {
        const opener = event.currentTarget;
        const dialog = document.createElement('dialog');
        dialog.className = 'studio-dialog submitted-proposal-source-dialog';
        dialog.setAttribute('aria-labelledby', 'incoming-local-review-title');
        dialog.innerHTML = `<form method="dialog"><header><div><h2 id="incoming-local-review-title">Review local proposals</h2></div>
            <button class="proposal-btn ghost">Close</button></header>
            <div class="submitted-proposal-source-body">
                <p role="status" data-local-import-status>Checking saved proposals against Tensology...</p>
                <div class="proposal-cards" data-local-import-rows></div>
            </div></form>`;
        dialog.addEventListener('close', () => {
            dialog.remove();
            opener.focus({ preventScroll: true });
        }, { once: true });
        document.body.appendChild(dialog);
        dialog.showModal();
        const status = dialog.querySelector('[data-local-import-status]');
        const list = dialog.querySelector('[data-local-import-rows]');
        const endpoint = '/workflows/studio/incoming/proposals/local-review';
        try {
            const { proposals } = await actions.api(endpoint, { cache: 'no-store' });
            if (!dialog.open) return;
            status.textContent = proposals.length ? '' : 'No local proposals need review.';
            const esc = actions.escapeHtml;
            for (const proposal of proposals) {
                const card = document.createElement('article');
                card.className = 'proposal-card';
                card.innerHTML = `<p class="proposal-project">${esc([proposal.project, proposal.source].filter(Boolean).join(' · '))}</p>
                    <h3 class="proposal-title">${esc(proposal.title)}</h3>
                    <p class="proposal-desc">${esc(proposal.description)}</p>
                    ${proposal.can_import ? '<div class="proposal-actions"><button type="button" class="proposal-btn primary">Import into Tensology</button></div>' : `<p class="proposal-desc">${esc(proposal.reason)}</p>`}`;
                const button = card.querySelector('button');
                button?.addEventListener('click', async () => {
                    button.disabled = true;
                    try {
                        await actions.api(endpoint, { method: 'POST', body: { key: proposal.key, revision: proposal.revision } });
                        card.remove();
                        status.textContent = 'Proposal imported into Tensology.';
                        if (dialog.open) dialog.querySelector('header button').focus();
                        void refreshIncomingData({ force: true });
                    } catch (error) {
                        button.disabled = false;
                        status.textContent = error.message || 'Could not import this proposal.';
                    }
                });
                list.appendChild(card);
            }
        } catch (error) {
            status.textContent = error.message || 'Could not check local proposals.';
        }
    }

    let autoAcceptProjectsCache = null;

    function _autoAcceptProjectKey(name) {
        return String(name || '').toLowerCase().replace(/[^a-z0-9]/g, '');
    }

    async function loadAutoAcceptProjects(configured) {
        const list = el('incoming-auto-accept-projects-list');
        if (!list) return;
        if (!autoAcceptProjectsCache) {
            try {
                const projects = await actions.api('/api/projects');
                autoAcceptProjectsCache = Array.isArray(projects) ? projects : [];
            } catch (_) {
                autoAcceptProjectsCache = [];
            }
        }
        const raw = Array.isArray(configured) ? configured : [];
        const ids = new Set(raw.filter((value) => /^\d+$/.test(String(value))).map((value) => Number(value)));
        const names = new Set(raw.filter((value) => !/^\d+$/.test(String(value))).map(_autoAcceptProjectKey).filter(Boolean));
        list.innerHTML = autoAcceptProjectsCache.length
            ? autoAcceptProjectsCache.map((project) => {
                const selected = ids.has(Number(project.id)) || names.has(_autoAcceptProjectKey(project.name));
                return `<label class="incoming-auto-accept-project"><input type="checkbox" data-incoming-auto-accept-project value="${Number(project.id)}"${selected ? ' checked' : ''}><span>${actions.escapeHtml(project.name || `Project #${project.id}`)}</span></label>`;
            }).join('')
            : '<span class="incoming-auto-accept-hint">No projects available.</span>';
    }

    async function saveAutoAcceptSettings({ enabled, projects } = {}) {
        const control = el('incoming-auto-accept');
        const targetEnabled = enabled === undefined ? control?.checked === true : enabled === true;
        const listEl = el('incoming-auto-accept-projects-list');
        const selected = Array.from(listEl?.querySelectorAll('[data-incoming-auto-accept-project]:checked') || []).map((cb) => Number(cb.value));
        const body = { enabled: targetEnabled };
        if (projects !== undefined) {
            body.projects = projects;
        } else if (listEl && listEl.querySelector('[data-incoming-auto-accept-project]')) {
            body.projects = selected;
        }
        const result = await actions.api('/workflows/studio/incoming/proposals/auto-accept', {
            method: 'PUT', body
        });
        if (control) control.checked = result.auto_accept === true;
        await loadAutoAcceptProjects(result.auto_accept_projects || body.projects || selected);
        return result;
    }

    function refreshIncomingData(options) {
        if (dismissExpiredBusy) return Promise.resolve();
        if (state.incomingLoad && !options?.force) return state.incomingLoad;
        if (!options?.force && state.incomingLoadedAt && Date.now() - state.incomingLoadedAt < 15_000) return Promise.resolve();
        connectIncomingPush();
        const seq = ++incomingLoadSeq;
        const force = Boolean(options?.force);
        if (force) state.incomingProposalSync = { state: 'pending' };
        setResyncBusy(true);
        if (force && context.workspaceMode === 'incoming') renderIncomingWorkspace();
        const load = (async () => {
            // Proposals and channels load in parallel; paint proposals as soon as
            // their own response returns. Soft load never sends refresh=1 / cache-bust.
            const proposalsUrl = force
                ? `/workflows/studio/incoming/proposals?limit=150&refresh=1`
                : `/workflows/studio/incoming/proposals?limit=150`;
            const channelsUrl = `/workflows/studio/incoming?limit=150`;
            const proposalsReq = actions.api(proposalsUrl, force ? { cache: 'no-store' } : undefined);
            const channelSeq = channelLoadSeq;
            const channelsReq = channelResyncBusy ? Promise.resolve(null)
                : actions.api(channelsUrl, force ? { cache: 'no-store' } : undefined);

            const paintProposals = proposalsReq.then((result) => {
                if (seq !== incomingLoadSeq) return;
                state.incomingProposals = result.proposals || [];
                state.incomingPendingMerges = result.pending_merges || [];
                state.incomingProposalsError = result.error || '';
                state.incomingProposalSync = result.sync || null;
                el('incoming-local-imports')?.classList.toggle('hidden', !result.can_review_local_imports);
                actions.renderSidebar();
                const autoAccept = el('incoming-auto-accept');
                if (autoAccept && !autoAccept.disabled) autoAccept.checked = result.auto_accept === true;
                loadAutoAcceptProjects(result.auto_accept_projects || []);
                setResyncBusy(false);
                if (context.workspaceMode === 'incoming') renderIncomingWorkspace();
            }, () => {
                if (seq !== incomingLoadSeq) return;
                state.incomingProposalsError = state.incomingProposals.length ? '' : 'Proposals are temporarily unavailable.';
                state.incomingProposalSync = { state: 'partial', error: 'Proposals are temporarily unavailable. Try Check incoming again.' };
                setResyncBusy(false);
                if (context.workspaceMode === 'incoming') renderIncomingWorkspace();
            });

            const paintChannels = channelsReq.then((data) => {
                if (data && seq === incomingLoadSeq && channelSeq === channelLoadSeq) paintIncomingChannels(data);
            }, () => {
                if (seq !== incomingLoadSeq || channelSeq !== channelLoadSeq) return;
                const retained = state.incoming.length ? ' Showing previously loaded conversations.' : '';
                state.incomingError = `Could not refresh conversations.${retained}`;
                actions.renderSidebar();
                if (context.workspaceMode === 'incoming') renderIncomingWorkspace();
            });

            await Promise.allSettled([paintProposals, paintChannels, proactive.load()]);
            if (seq !== incomingLoadSeq) return;
            state.incomingLoadedAt = Date.now();
            state.incomingLoad = null;
            setResyncBusy(false);
        })();
        state.incomingLoad = load;
        return load;
    }

    // Event-driven Incoming: WS covers dismiss/create/new proposals. Soft refresh on
    // tab focus only (hits the server list cache). Resync button stays force=true.
    function incomingVisible() {
        return context.workspaceMode === 'incoming' && document.visibilityState === 'visible';
    }
    function startIncomingAutoRefresh() {
        const onReturn = () => {
            if (incomingVisible() && !state.incomingLoad && (!state.incomingLoadedAt || Date.now() - state.incomingLoadedAt > 5_000)) {
                refreshIncomingData();
            }
        };
        document.addEventListener('visibilitychange', onReturn);
        window.addEventListener('focus', onReturn);
    }

    function bindEvents() {
        connectIncomingPush();
        proactive.bindEvents();
        document.querySelectorAll('[data-incoming-filter]').forEach((button) =>
            button.addEventListener('click', () => {
                state.incomingFilter = button.dataset.incomingFilter || 'all';
                state.incomingMobileDetail = false;
                syncIncomingUrl();
                renderIncomingWorkspace();
            })
        );
        if (!context.embeddedProposalReview) {
            window.addEventListener('popstate', () => {
                if (context.workspaceMode !== 'incoming') return;
                readIncomingUrlState();
                renderIncomingWorkspace();
            });
        }
        document.querySelectorAll('[data-incoming-back]').forEach((button) => button.addEventListener('click', () => {
            state.incomingMobileDetail = false;
            el('incoming-workspace').classList.remove('incoming-detail-open');
            el(`incoming-panel-${state.incomingFilter}`)?.querySelector('.selected')?.focus();
        }));
        el('incoming-resync')?.addEventListener('click', checkIncoming);
        el('incoming-local-imports')?.addEventListener('click', reviewLocalProposals);
        document.querySelectorAll('[data-incoming-channel-resync]').forEach((button) =>
            button.addEventListener('click', () => resyncIncomingChannel(button))
        );
        el('incoming-dismissed-toggle')?.addEventListener('click', () => toggleDismissedPanel());
        el('incoming-dismiss-expired')?.addEventListener('click', dismissExpiredProposals);
        el('incoming-dismissed-panel')?.addEventListener('keydown', (event) => {
            if (event.key === 'Escape') { toggleDismissedPanel(false); el('incoming-dismissed-toggle')?.focus(); }
        });
        el('incoming-auto-accept')?.addEventListener('change', async (event) => {
            const control = event.target;
            const enabled = control.checked;
            control.disabled = true;
            try {
                await saveAutoAcceptSettings({ enabled });
                actions.toast(enabled ? 'Auto-accept enabled for the selected projects.' : 'Auto-accept disabled.');
            } catch (error) {
                control.checked = !enabled;
                actions.toast(error.message || 'Could not save auto-accept.', 'error');
            } finally {
                control.disabled = false;
            }
            refreshIncomingData({ force: true });
        });
        el('incoming-auto-accept-projects-list')?.addEventListener('change', async (event) => {
            const checkbox = event.target.closest?.('[data-incoming-auto-accept-project]');
            if (!checkbox) return;
            checkbox.disabled = true;
            try {
                const result = await saveAutoAcceptSettings();
                actions.toast(result.auto_accept === true
                    ? 'Saved auto-accept projects.'
                    : 'Projects saved. Auto-accept is off until you switch it on.', 'success');
            } catch (error) {
                checkbox.checked = !checkbox.checked;
                actions.toast(error.message || 'Could not save auto-accept projects.', 'error');
            } finally {
                checkbox.disabled = false;
            }
            refreshIncomingData({ force: true });
        });
        el('incoming-mail-project-form')?.addEventListener('submit', saveMailProject);
        el('incoming-mail-project-dialog')?.addEventListener('cancel', event => {
            if (el('incoming-mail-project-select').disabled) event.preventDefault();
        });
        startIncomingAutoRefresh();
        el('incoming-link-form').addEventListener('submit', (event) => {
            event.preventDefault();
            linkIncomingConversation();
        });
    }
    if (typeof window !== 'undefined') {
        window.DecisionsIncoming = Object.assign(window.DecisionsIncoming || {}, { openFilePreview });
    }
    return {
        leave() {
            proposalReadRequest?.controller.abort();
            clearProposalReview();
        },
        bindEvents,
        incomingProposalCount,
        incomingConversations,
        openFilePreview,
        clearProposalReview,
        openProposalReview,
        openSubmittedProposalSource,
        closeSubmittedProposalSource,
        mountProposalReview(proposal) {
            state.incomingProposals = [proposal];
            openProposalDetail(proposal.id, { reviewKey: proposal.review_key });
        },
        refreshIncomingData,
        renderIncomingWorkspace,
        unlinkIncomingChannel
    };
}

// 2026-10-22 height: size the visible Incoming channel panel in JS so its bottom is flush with the
// viewport bottom at any window height (height = innerHeight - panel top). Inner lists scroll internally.
function fitIncomingPanels() {
    const ws = document.getElementById('incoming-workspace');
    if (!ws) return;
    ws.querySelectorAll('.incoming-folder-panel').forEach(panel => {
        if (panel.classList.contains('hidden') || !panel.getClientRects().length) { panel.style.removeProperty('height'); return; }
        const top = panel.getBoundingClientRect().top;
        // 2026-10-22 incomingpad: stop at the workspace's bottom gutter (CSS padding-bottom on
        // .scheduled-workspace-inner) and inside the frame's bottom border, instead of the raw viewport bottom.
        const frame = panel.parentElement;
        const inner = frame && frame.closest('.scheduled-workspace-inner');
        const gutter = inner ? (parseFloat(getComputedStyle(inner).paddingBottom) || 0) : 0;
        const frameBorder = frame ? (parseFloat(getComputedStyle(frame).borderBottomWidth) || 0) : 0;
        const limit = Math.min(window.innerHeight - gutter, frame.getBoundingClientRect().bottom) - frameBorder;
        let h = Math.max(0, Math.floor(limit - top));
        panel.style.setProperty('height', `${h}px`);
        panel.style.setProperty('flex', '0 0 auto');
        // Trim anything (padding/border/margin of the panel or its wrappers up to the shell) still past the viewport.
        let over = 0;
        for (let node = panel; node && node.id !== 'studio-shell'; node = node.parentElement) {
            const mb = parseFloat(getComputedStyle(node).marginBottom) || 0;
            over = Math.max(over, node.getBoundingClientRect().bottom + mb - (node === panel ? limit : window.innerHeight));
        }
        if (over > 0.5) panel.style.setProperty('height', `${Math.max(0, h - Math.ceil(over))}px`);
    });
}
let fitIncomingFrame = 0;
function scheduleFitIncomingPanels() {
    if (fitIncomingFrame) return;
    fitIncomingFrame = requestAnimationFrame(() => { fitIncomingFrame = 0; fitIncomingPanels(); });
}
if (typeof window !== 'undefined') {
    window.addEventListener('resize', scheduleFitIncomingPanels);
    const startFitIncoming = () => {
        scheduleFitIncomingPanels();
        const ws = document.getElementById('incoming-workspace');
        if (!ws) return;
        new MutationObserver(scheduleFitIncomingPanels).observe(ws, { subtree: true, attributes: true, attributeFilter: ['class', 'hidden'] });
        if (ws.parentElement) new MutationObserver(scheduleFitIncomingPanels).observe(ws.parentElement, { attributes: true, subtree: false, childList: true });
        new MutationObserver(scheduleFitIncomingPanels).observe(ws, { attributes: true, attributeFilter: ['class', 'hidden', 'style'] });
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', startFitIncoming, { once: true });
    else startFitIncoming();
}
