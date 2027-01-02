import { bindWorkflowStepNumbers, nextWorkflowLoopId, workflowLoopHtml, workflowStepDataAttrs, workflowStepNumbersHtml, workflowViewSwitchHtml } from '../../shared/workflow-loop.js?v=20261022-threadring2';
import { shortModelName } from '../../../shared/model_variant.js?v=20261022-composer6';
import { splitProposalSourceContext } from './source-context.js?v=20261110-readable1';
import { splitClientDraft } from './client-draft.js?v=20261112-message-client';
import { patchChildren } from '../../shell/dom-patch.js?v=20261224-perf-r3';
import {
    detectBlastRadiusBadge,
    extractVisualReceipts,
    findReviewFile,
    parseTestSummaryBadge,
    renderCompactInlineDiffHtml,
} from '../inline-diff.js?v=20261228-diff2';
import { classifyToolKind, friendlyToolLabel, toolIconSvg } from './tool-icons.js?v=20261230-ux100x';
import {
    extractResponseMediaArtifacts,
    parseFileRef,
    renderInlineFileChipHtml,
    renderMediaArtifactsStripHtml,
    renderProgressTimelineHtml,
    separateStructuredProgress,
} from './response-formatter.js?v=20261231-phase2';
import { renderUnifiedExecutionRailHtml } from './execution-rail.js?v=20261231-experience1';
import { checkpointGateAwaitingApproval, executionStatus, executionLabel, presentedRunStatus, workflowSteps, executionOutcome, executionRecoverySummary, uniqueExecutionEvents } from './execution-state.js?v=20261231-phase4';
import { renderSwarmDeckHtml } from './swarm-deck.js?v=20261231-phase4';
// Owns threads transcript rendering, interactions, and private view state.
export function createThreadsTranscript({ context, actions, el, token }) {
    const activityDisclosureState = new Map();
    const activityExecutionStates = new Map();
    const activityUserChoices = new Set();
    const workerGuidanceOpen = new Set();
    const workerGuidanceDrafts = new Map();
    const inlineDiffOpenState = new Map();
    const workflowViewModes = new Map();
    function currentWorkflowRunner() {
        const runId = actions.workflowRunId?.(context.currentWorkflowRun);
        return runId ? el('message-list').querySelector(`[data-workflow-runner][data-run-id="${runId}"]`) : null;
    }
    function updateScrollBottomButton() {
        const conversation = el('conversation');
        const btn = el('thread-scroll-bottom');
        if (!conversation || !btn) return;
        const distanceFromBottom = conversation.scrollHeight - conversation.scrollTop - conversation.clientHeight;
        const show = distanceFromBottom > 140;
        btn.classList.toggle('hidden', !show);
        if (!show) {
            el('thread-scroll-bottom-dot')?.classList.add('hidden');
        }
    }
    function scrollToBottom(behavior = 'smooth') {
        const conversation = el('conversation');
        if (!conversation) return;
        conversation.scrollTo({ top: conversation.scrollHeight, behavior });
        el('thread-scroll-bottom-dot')?.classList.add('hidden');
        window.setTimeout(updateScrollBottomButton, 220);
    }
    el('conversation')?.addEventListener('scroll', updateScrollBottomButton, { passive: true });
    el('thread-scroll-bottom')?.addEventListener('click', () => scrollToBottom('smooth'));

    function openMediaLightbox({ url, kind = 'image', label = 'Media preview' }) {
        let safeUrl;
        try { safeUrl = new URL(url, location.href); } catch (_) { return; }
        if (!['http:', 'https:'].includes(safeUrl.protocol)) return;
        document.querySelector('.visual-receipt-lightbox')?.close?.();
        const trigger = document.activeElement;
        const box = document.createElement('dialog');
        box.className = 'visual-receipt-lightbox';
        box.setAttribute('aria-label', label);
        const src = actions.escapeHtml(safeUrl.href);
        const mediaEl = kind === 'video'
            ? `<video src="${src}" controls preload="metadata" playsinline class="visual-receipt-video"></video>`
            : kind === 'audio'
            ? `<div class="visual-receipt-audio-wrap"><audio src="${src}" controls preload="metadata"></audio></div>`
            : `<img src="${src}" alt="${actions.escapeHtml(label)}">`;
        box.innerHTML = `<div class="visual-receipt-lightbox-inner"><header><span>${actions.escapeHtml(label)}</span><div class="visual-receipt-lightbox-actions"><a href="${src}" target="_blank" rel="noopener" class="visual-receipt-open-tab">Open original</a><button type="button" data-close-lightbox aria-label="Close preview">×</button></div></header><p class="media-preview-error hidden" role="status">This preview is unavailable. Open the original file to inspect it.</p>${mediaEl}</div>`;
        box.addEventListener('close', () => {
            box.querySelectorAll('audio,video').forEach(media => { media.pause(); media.removeAttribute('src'); media.load(); });
            box.remove();
            if (trigger?.isConnected) trigger.focus({preventScroll: true});
        }, {once: true});
        box.addEventListener('click', event => {
            if (event.target === box || event.target.closest?.('[data-close-lightbox]')) box.close();
        });
        box.querySelector('img,video,audio')?.addEventListener('error', () => {
            box.querySelector('.media-preview-error')?.classList.remove('hidden');
        }, {once: true});
        document.body.appendChild(box);
        box.showModal();
        box.querySelector('[data-close-lightbox]')?.focus({preventScroll: true});
    }

    el('message-list')?.addEventListener('input', event => {
        const form = event.target?.closest?.('[data-swarm-steer-form]');
        if (form) workerGuidanceDrafts.set(form.dataset.swarmSteerForm, event.target.value);
    });
    el('message-list')?.addEventListener('submit', async (event) => {
        const steerForm = event.target?.closest?.('[data-swarm-steer-form]');
        if (!steerForm) return;
        event.preventDefault();
        const subagentId = steerForm.dataset.swarmSteerForm || '';
        const input = steerForm.querySelector('input[name="guidance"]');
        const guidance = String(input?.value || '').trim();
        const chatId = Number(context.currentChat?.id || 0);
        if (!chatId || !subagentId || !guidance) return;
        const btn = steerForm.querySelector('button[type="submit"]');
        if (btn) {
            btn.disabled = true;
            btn.textContent = 'Sending...';
        }
        try {
            const resp = await actions.api(`/workflows/studio/tasks/${chatId}/subagents/${encodeURIComponent(subagentId)}`, {
                method: 'PATCH',
                body: { guidance },
            });
            if (resp && Array.isArray(resp.subagents) && context.currentChat) {
                context.currentChat.development_subagents = resp.subagents;
            }
            workerGuidanceDrafts.delete(subagentId);
            workerGuidanceOpen.delete(subagentId);
            if (input) input.value = '';
            steerForm.classList.add('hidden');
            (actions.showToast || actions.toast)?.('Guidance accepted for the worker.');
            syncDurableTurnActivity();
        } catch (_) {
            (actions.showToast || actions.toast)?.('Could not send guidance. Your draft is preserved.');
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.textContent = 'Send';
            }
        }
    });

    el('message-list')?.addEventListener('click', async (event) => {
        const summary = event.target?.closest?.('summary');
        if (summary?.parentElement?.dataset.activityKey) {
            const key = summary.parentElement.dataset.activityKey;
            activityUserChoices.add(key);
            activityDisclosureState.set(key, !summary.parentElement.open);
        }
        const fileChip = event.target?.closest?.('[data-file-peek-path]');
        if (fileChip) {
            event.preventDefault();
            event.stopPropagation();
            const filePath = fileChip.dataset.filePeekPath || '';
            const line = Number(fileChip.dataset.filePeekLine || 1);
            if (filePath) {
                if (findReviewFile(context, filePath) && typeof actions.openDiffDrawer === 'function') {
                    actions.openDiffDrawer(filePath, fileChip);
                } else if (typeof actions.openFilePeek === 'function') {
                    actions.openFilePeek(filePath, line, fileChip);
                } else if (typeof actions.openDiffDrawer === 'function') {
                    actions.openDiffDrawer(filePath, fileChip);
                }
            }
            return;
        }
        const mediaTrigger = event.target?.closest?.('[data-media-preview-path]');
        if (mediaTrigger) {
            event.preventDefault();
            event.stopPropagation();
            const path = mediaTrigger.dataset.mediaPreviewPath || '';
            const kind = mediaTrigger.dataset.mediaPreviewKind || 'image';
            const label = mediaTrigger.dataset.mediaPreviewLabel || path.split('/').pop() || 'Media';
            const projectId = Number(context.currentChat?.project_id || context.selectedProjectId || 0);
            const url =
                mediaTrigger.dataset.mediaPreviewUrl ||
                (projectId && path
                    ? `/api/projects/${encodeURIComponent(String(projectId))}/files/media?path=${encodeURIComponent(path)}`
                    : '');
            if (url) openMediaLightbox({ url, kind, label });
            return;
        }
        const codeCopy = event.target?.closest?.('[data-code-copy]');
        if (codeCopy) {
            event.preventDefault();
            const pre = codeCopy.closest('.code-block-wrap')?.querySelector('pre code');
            const text = pre?.textContent || '';
            if (text) {
                actions.copyText?.(text, 'Code copied.');
                const prev = codeCopy.textContent;
                codeCopy.textContent = 'Copied';
                window.setTimeout(() => {
                    if (codeCopy.isConnected) codeCopy.textContent = prev;
                }, 1400);
            }
            return;
        }
        const steerToggle = event.target?.closest?.('[data-swarm-steer-toggle]');
        if (steerToggle) {
            event.preventDefault();
            event.stopPropagation();
            const lane = steerToggle.closest('[data-swarm-lane]');
            const form = lane?.querySelector('[data-swarm-steer-form]');
            if (form) {
                form.classList.toggle('hidden');
                if (!form.classList.contains('hidden')) { workerGuidanceOpen.add(form.dataset.swarmSteerForm); form.querySelector('input')?.focus(); }
                else workerGuidanceOpen.delete(form.dataset.swarmSteerForm);
            }
            return;
        }
        const swarmStop = event.target?.closest?.('[data-swarm-stop]');
        if (swarmStop) {
            event.preventDefault();
            event.stopPropagation();
            const subagentId = swarmStop.dataset.swarmStop || '';
            const chatId = Number(context.currentChat?.id || 0);
            if (!chatId || !subagentId) return;
            swarmStop.disabled = true;
            swarmStop.textContent = 'Stopping...';
            try {
                const resp = await actions.api(`/workflows/studio/tasks/${chatId}/subagents/${encodeURIComponent(subagentId)}`, {
                    method: 'PATCH',
                    body: { status: 'stopped' },
                });
                if (resp && Array.isArray(resp.subagents) && context.currentChat) {
                    context.currentChat.development_subagents = resp.subagents;
                    syncDurableTurnActivity();
                }
                (actions.showToast || actions.toast)?.('Stop requested for the worker.');
            } catch (_) {
                swarmStop.disabled = false;
                swarmStop.textContent = 'Stop';
                (actions.showToast || actions.toast)?.('Could not stop the worker.', 'error');
            }
            return;
        }
        const openStudio = event.target?.closest?.('[data-open-diff-drawer]');
        if (openStudio) {
            event.preventDefault();
            event.stopPropagation();
            actions.openDiffDrawer?.(openStudio.dataset.openDiffDrawer || '', openStudio);
            return;
        }
        const thumb = event.target?.closest?.('[data-visual-receipt-url]');
        if (thumb) {
            event.preventDefault();
            openMediaLightbox({
                url: thumb.dataset.visualReceiptUrl || '',
                kind: 'image',
                label: thumb.dataset.visualReceiptLabel || 'Visual receipt',
            });
            return;
        }
        const commentTrigger = event.target?.closest?.('[data-inline-comment-trigger]');
        if (commentTrigger) {
            event.preventDefault();
            event.stopPropagation();
            const path = commentTrigger.dataset.commentPath || '';
            const line = commentTrigger.dataset.commentLine || '';
            const lineRow = commentTrigger.closest('.inline-diff-line');
            const existing = lineRow?.nextElementSibling?.classList.contains('inline-comment-row')
                ? lineRow.nextElementSibling
                : null;
            if (existing) {
                existing.remove();
                return;
            }
            if (lineRow) {
                const formRow = document.createElement('form');
                formRow.className = 'inline-comment-row';
                formRow.innerHTML = `<span class="inline-comment-ref">${actions.escapeHtml(path)}:${actions.escapeHtml(line)}</span><input type="text" name="comment" required placeholder="Tell the agent what to change on this line..."><button type="submit">Queue</button><button type="button" data-cancel-inline-comment aria-label="Cancel">×</button>`;
                formRow.addEventListener('click', (ev) => {
                    if (ev.target.closest?.('[data-cancel-inline-comment]')) formRow.remove();
                });
                formRow.addEventListener('submit', (ev) => {
                    ev.preventDefault();
                    const note = String(formRow.querySelector('input')?.value || '').trim();
                    if (!note) return;
                    const snippet = `On \`${path}:${line}\`: ${note}`;
                    const composer = el('task-prompt') || document.querySelector('#task-prompt, textarea[name="message"]');
                    if (composer) {
                        composer.value = composer.value ? `${composer.value.trim()}\n${snippet}` : snippet;
                        composer.dispatchEvent(new Event('input', { bubbles: true }));
                        composer.focus();
                    }
                    formRow.remove();
                });
                lineRow.insertAdjacentElement('afterend', formRow);
                formRow.querySelector('input')?.focus();
            }
            return;
        }
        const toggleBtn = event.target?.closest?.('[data-inline-diff-toggle]');
        if (!toggleBtn) return;
        event.preventDefault();
        event.stopPropagation();
        const path = toggleBtn.dataset.inlineDiffToggle || '';
        const diffKey = toggleBtn.dataset.inlineDiffKey || activityKey(`inline-diff:${path}`);
        const nextOpen = !inlineDiffOpenState.get(diffKey);
        inlineDiffOpenState.set(diffKey, nextOpen);
        toggleBtn.classList.toggle('is-open', nextOpen);
        toggleBtn.setAttribute('aria-expanded', nextOpen ? 'true' : 'false');
        const wrap = toggleBtn.closest('.turn-event-file-wrap');
        const slot = wrap?.querySelector('[data-inline-diff-slot]');
        if (!slot) return;
        if (!nextOpen) {
            slot.innerHTML = '';
            return;
        }
        let reviewFile = findReviewFile(context, path);
        if (!reviewFile && typeof actions.ensureChangeReview === 'function') {
            slot.innerHTML = '<div class="inline-diff-empty">Loading color-coded diff...</div>';
            try {
                await actions.ensureChangeReview();
            } catch (_) {}
            reviewFile = findReviewFile(context, path);
        }
        if (inlineDiffOpenState.get(diffKey)) {
            slot.innerHTML = renderCompactInlineDiffHtml(reviewFile, { escapeHtml: actions.escapeHtml });
        }
    });
    if (!window.__decisionsThreadShortcutsBound) {
        window.__decisionsThreadShortcutsBound = true;
        document.addEventListener('keydown', (event) => {
            if (event.metaKey || event.ctrlKey || event.altKey) return;
            const tag = String(event.target?.tagName || '').toLowerCase();
            if (tag === 'input' || tag === 'textarea' || tag === 'select' || event.target?.isContentEditable) return;
            const list = el('message-list');
            if (!list || !list.children.length) return;
            if (event.key === 'G' && event.shiftKey) {
                event.preventDefault();
                scrollToBottom('smooth');
                return;
            }
            if (event.key === 'e') {
                const disclosures = list.querySelectorAll('.exec-rail, .live-activity, .turn-activity-timeline');
                const latest = disclosures[disclosures.length - 1];
                if (latest) {
                    event.preventDefault();
                    latest.open = !latest.open;
                    activityDisclosureState.set(latest.dataset.activityKey, latest.open);
                    activityUserChoices.add(latest.dataset.activityKey);
                }
            } else if (event.key === 'd') {
                const hasChanges = Boolean(
                    context.changeReview?.review_files?.length || context.currentRun?.changes?.files?.length
                );
                if (hasChanges && typeof actions.openDiffDrawer === 'function') {
                    event.preventDefault();
                    actions.openDiffDrawer('');
                }
            }
        });
    }
    function activityKey(value) {
        return `${context.currentChat?.id || ''}:${value}`;
    }
    function captureActivityState(root) {
        root.querySelectorAll('details[data-activity-key]').forEach((node) => {
            activityDisclosureState.set(node.dataset.activityKey, node.open);
            activityExecutionStates.set(node.dataset.activityKey, node.dataset.executionStatus);
        });
        const focused = document.activeElement;
        const worker = focused?.closest?.('[data-swarm-steer-form]');
        return worker ? {workerId: worker.dataset.swarmSteerForm, start:focused.selectionStart, end:focused.selectionEnd} : focused?.tagName === 'SUMMARY' ? focused.parentElement?.dataset.activityKey : null;
    }
    function restoreActivityState(root, focusedKey) {
        let focusTarget = null;
        root.querySelectorAll('details[data-activity-key]').forEach((node) => {
            const key = node.dataset.activityKey;
            const previousStatus = activityExecutionStates.get(key);
            const nextStatus = node.dataset.executionStatus;
            if (nextStatus && previousStatus && previousStatus !== nextStatus && !activityUserChoices.has(key)) {
                node.open = ['running', 'waiting', 'failed', 'partial', 'stopping', 'stopped'].includes(nextStatus);
                activityDisclosureState.set(key, node.open);
            } else node.open = activityDisclosureState.get(key) ?? node.open;
            if (focusedKey === node.dataset.activityKey) focusTarget = node.querySelector(':scope > summary');
        });
        root.querySelectorAll('[data-swarm-steer-form]').forEach(form => {
            const id = form.dataset.swarmSteerForm;
            form.classList.toggle('hidden', !workerGuidanceOpen.has(id));
            const input = form.querySelector('input');
            if (input && workerGuidanceDrafts.has(id)) input.value = workerGuidanceDrafts.get(id);
            if (input && focusedKey?.workerId === id && workerGuidanceOpen.has(id)) {
                input.focus({preventScroll:true});
                input.setSelectionRange(focusedKey.start, focusedKey.end);
            }
        });
        focusTarget?.focus({ preventScroll: true });
    }
    // The server stores UTC; some fields (turn_started_at) come without a zone suffix, which
    // the browser read as local time (a 14:49 SAST run showed "12:49 PM"). Treat them as UTC.
    function serverDate(timestamp) {
        if (!timestamp) return new Date(NaN);
        const text = String(timestamp);
        return new Date(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(text) ? `${text}Z` : text);
    }
    // Instant notices (e.g. "Ticket created in Backlog.", zero-duration assistant rows) are saved as
    // their own row after the run's reply row, so they listed below a reply that finished minutes
    // later. Move each one up to its real time; every other row keeps the server order.
    function chronologicalNotices(messages) {
        const out = messages.slice();
        const at = (message) => serverDate(message?.timestamp).getTime();
        for (let i = 1; i < out.length; i += 1) {
            const message = out[i];
            if ((message.role || 'assistant') !== 'assistant' || message.spoken) continue;
            if (message.turn_duration_seconds === undefined || Number(message.turn_duration_seconds) !== 0) continue;
            const time = at(message);
            if (!Number.isFinite(time)) continue;
            let target = i;
            while (target > 0) {
                const previous = at(out[target - 1]);
                if (!Number.isFinite(previous) || previous <= time) break;
                target -= 1;
            }
            if (target < i) {
                out.splice(i, 1);
                out.splice(target, 0, message);
            }
        }
        return out;
    }
    function messageTime(timestamp) {
        if (!timestamp) return '';
        const date = serverDate(timestamp);
        return Number.isNaN(date.getTime()) ? '' : date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' });
    }

    function turnTimingHtml(message) {
        const startedAt = message.turn_started_at || message.timestamp;
        const startedLabel = messageTime(startedAt);
        if (!startedLabel) return '';
        const rawDuration = Number(message.turn_duration_seconds);
        const hasDuration = Number.isFinite(rawDuration) && rawDuration > 0;
        const duration = hasDuration ? actions.formatSeconds(rawDuration, true) : '';
        return `<div class="message-timing" aria-label="Started ${actions.escapeHtml(startedLabel)}${hasDuration ? `, worked for ${actions.escapeHtml(duration)}` : ''}"><time datetime="${actions.escapeHtml(startedAt)}">${actions.escapeHtml(startedLabel)}</time>${hasDuration ? `<span aria-hidden="true">·</span><span>${actions.escapeHtml(duration)}</span>` : ''}</div>`;
    }

    function markdownInline(line) {
        const tokens = [];
        const hold = (html) => {
            const token = `@@DECISIONS_INLINE_${tokens.length}@@`;
            tokens.push(html);
            return token;
        };
        let rendered = line
            .replace(/`([^`]+)`/g, (_match, content) => {
                if (/^https?:\/\/[^\s]+$/i.test(content)) {
                    return hold(`<a class="inline-code-link" href="${content}" target="_blank" rel="noopener"><code>${content}</code></a>`);
                }
                const parsedRef = parseFileRef(content);
                if (parsedRef) {
                    return hold(renderInlineFileChipHtml(parsedRef, { escapeHtml: actions.escapeHtml }));
                }
                return hold(`<code>${content}</code>`);
            })
            .replace(/\[([^\]]+)\]\((file:\/\/[^)\s]+)\)/gi, (_match, label, url) => {
                const parsedRef = parseFileRef(url);
                if (parsedRef) {
                    return hold(renderInlineFileChipHtml(parsedRef, { escapeHtml: actions.escapeHtml, label }));
                }
                return hold(`<span class="file-ref">${label}</span>`);
            })
            .replace(/\[([^\]]+)\]\((\/development\/threads\/[1-9][0-9]*\/)\)/g, (_match, label, url) => hold(`<a href="${url}">${label}</a>`))
            .replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/gi, (_match, label, url) => hold(`<a href="${url}" target="_blank" rel="noopener">${label}</a>`))
            .replace(/https?:\/\/[^\s<]+/gi, (value) => {
                const trailing = value.match(/[),.!?:;]+$/)?.[0] || '';
                const url = trailing ? value.slice(0, -trailing.length) : value;
                return `${hold(`<a href="${url}" target="_blank" rel="noopener">${url}</a>`)}${trailing}`;
            })
            .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
            .replace(/\*([^*]+)\*/g, '<em>$1</em>');
        tokens.forEach((html, index) => {
            rendered = rendered.replace(`@@DECISIONS_INLINE_${index}@@`, html);
        });
        return rendered;
    }

    function markdownCodeBlock(language, code) {
        const normalizedLanguage = String(language || '')
            .trim()
            .toLowerCase()
            .replace(/[^a-z0-9_-]/g, '');
        const diff = normalizedLanguage === 'diff' || normalizedLanguage === 'patch';
        const lines = code
            .replace(/^\n|\n$/g, '')
            .split('\n')
            .map((line) => {
                let className = 'code-line';
                if (diff && /^\+(?!\+\+)/.test(line)) className += ' diff-add';
                else if (diff && /^-(?!--)/.test(line)) className += ' diff-remove';
                else if (diff && /^@@/.test(line)) className += ' diff-meta';
                return `<span class="${className}">${line || ' '}</span>`;
            })
            .join('');
        const langBadge = normalizedLanguage ? `<span class="code-block-lang">${normalizedLanguage}</span>` : '<span></span>';
        return `<div class="code-block-wrap"><div class="code-block-head">${langBadge}<button type="button" class="code-block-copy" data-code-copy>Copy</button></div><pre class="code-block${normalizedLanguage ? ` language-${normalizedLanguage}` : ''}"><code>${lines}</code></pre></div>`;
    }

    function markdownTableCells(line) {
        return line
            .trim()
            .replace(/^\||\|$/g, '')
            .split('|')
            .map((cell) => cell.trim());
    }

    function markdownTableHtml(headers, rows) {
        const heading = headers.map((cell) => `<th>${markdownInline(cell)}</th>`).join('');
        const body = rows.map((row) => `<tr>${headers.map((_header, index) => `<td>${markdownInline(row[index] || '')}</td>`).join('')}</tr>`).join('');
        return `<div class="md-table-wrap"><table><thead><tr>${heading}</tr></thead><tbody>${body}</tbody></table></div>`;
    }

    function markdownLineHtml(trimmed) {
        const heading = trimmed.match(/^(#{1,4})\s+(.+)$/);
        if (heading) {
            const level = Math.min(4, heading[1].length + 1);
            return `<h${level}>${markdownInline(heading[2])}</h${level}>`;
        }
        const bullet = trimmed.match(/^[-*]\s+(.+)$/);
        if (bullet) return `<div class="md-list-item"><span>•</span><div>${markdownInline(bullet[1])}</div></div>`;
        const numbered = trimmed.match(/^(\d+)\.\s+(.+)$/);
        if (numbered) return `<div class="md-list-item"><span>${numbered[1]}.</span><div>${markdownInline(numbered[2])}</div></div>`;
        return `<p>${markdownInline(trimmed)}</p>`;
    }

    function markdownTableAt(lines, startIndex) {
        const headerLine = lines[startIndex].trim();
        const dividerLine = lines[startIndex + 1];
        if (!/^\|.*\|$/.test(headerLine) || !dividerLine) return null;
        const divider = markdownTableCells(dividerLine).every((cell) => /^:?-{3,}:?$/.test(cell));
        if (!divider) return null;
        const rows = [];
        let nextIndex = startIndex + 2;
        while (nextIndex < lines.length && /^\|.*\|$/.test(lines[nextIndex].trim())) {
            rows.push(markdownTableCells(lines[nextIndex]));
            nextIndex += 1;
        }
        return {
            html: markdownTableHtml(markdownTableCells(headerLine), rows),
            nextIndex
        };
    }

    function markdownBlockAt(lines, index) {
        const trimmed = lines[index].trim();
        if (!trimmed) return { html: '<div class="md-gap"></div>', nextIndex: index + 1 };
        if (/^@@DECISIONS_CODE_\d+@@$/.test(trimmed)) return { html: trimmed, nextIndex: index + 1 };
        const table = markdownTableAt(lines, index);
        if (table) return table;
        return { html: markdownLineHtml(trimmed), nextIndex: index + 1 };
    }

    function assistantMarkdown(value) {
        const codeBlocks = [];
        const safe = actions.escapeHtml(value || '').replace(/```([^\n]*)\n?([\s\S]*?)```/g, (_match, language, code) => {
            const token = `@@DECISIONS_CODE_${codeBlocks.length}@@`;
            codeBlocks.push(markdownCodeBlock(language, code));
            return token;
        });
        const lines = safe.split('\n');
        const rendered = [];
        let index = 0;
        while (index < lines.length) {
            const block = markdownBlockAt(lines, index);
            rendered.push(block.html);
            index = block.nextIndex;
        }
        return codeBlocks.reduce((html, block, index) => html.replace(`@@DECISIONS_CODE_${index}@@`, block), rendered.join(''));
    }

    function activityHtml(activity) {
        const status = activity.status ? String(activity.status).toLowerCase() : '';
        const rawTitle = activity.title || activity.tool_name || activity.event_type || 'Activity';
        const title = /^request received$/i.test(rawTitle) ? 'Analyzing request' : rawTitle;
        let detail = activity.summary || activity.result_summary || activity.detail || activity.result_detail || '';
        const titleUrl = firstHttpUrl(title);
        const detailUrl = firstHttpUrl(detail);
        if (titleUrl && detailUrl && normalizedHttpUrl(titleUrl).replace(/\/$/, '') === normalizedHttpUrl(detailUrl).replace(/\/$/, '')) {
            const remainder = String(detail)
                .replace(detailUrl, '')
                .replace(/^\s*(?:opened\s+url\s*:\s*)?/i, '')
                .trim();
            detail = remainder;
        }
        const route = /route|model|provider|dispatch/i.test(`${activity.event_type || ''} ${title}`);
        const icon = status === 'failed' ? '!' : status === 'running' ? '●' : status === 'completed' ? '✓' : route ? '↻' : '·';
        return `<div class="activity-row${route ? ' route' : ''}${status === 'failed' ? ' failed' : ''}">
            <span class="activity-icon">${icon}</span>
            <div><div class="activity-title">${linkifyActivityText(title)}</div>${detail ? `<div class="activity-detail">${linkifyActivityText(detail)}</div>` : ''}</div>
            ${status ? `<span class="activity-meta">${actions.escapeHtml(status)}</span>` : ''}
        </div>`;
    }

    function activityDedupeText(value) {
        return String(value || '')
            .toLowerCase()
            .replace(/\s+/g, ' ')
            .trim();
    }

    function activityDedupeKeys(activity) {
        const kind = turnEventKind(activity);
        const values = [activity?.title, activity?.summary, activity?.result_summary, activity?.detail, activity?.result_detail]
            .map(activityDedupeText)
            .filter(Boolean);
        return new Set(values.map((value) => `${kind}:${value}`));
    }

    function durableActivityDedupeKeys(turns) {
        const keys = new Set();
        (turns || [])
            .flatMap((turn) => turn.events || [])
            .forEach((event) => {
                const type = String(event?.event_type || '').toLowerCase();
                if (!['tool_completed', 'tool_failed', 'tool_waiting'].includes(type)) return;
                activityDedupeKeys(event).forEach((key) => keys.add(key));
            });
        return keys;
    }

    function isDurableActivityDuplicate(activity, keys) {
        return Array.from(activityDedupeKeys(activity)).some((key) => keys.has(key));
    }

    function firstHttpUrl(value) {
        const match = String(value || '').match(/https?:\/\/[^\s<>"']+/i);
        return match ? match[0].replace(/[),.;!?]+$/, '') : '';
    }

    function normalizedHttpUrl(value) {
        try {
            const parsed = new URL(String(value || ''));
            if (!['http:', 'https:'].includes(parsed.protocol)) return '';
            return parsed.href;
        } catch (_error) {
            return '';
        }
    }

    function linkifyActivityText(value) {
        const text = String(value || '');
        const matcher = /https?:\/\/[^\s<>"']+/gi;
        let cursor = 0;
        let rendered = '';
        for (const match of text.matchAll(matcher)) {
            const rawMatch = match[0];
            const url = rawMatch.replace(/[),.;!?]+$/, '');
            const suffix = rawMatch.slice(url.length);
            const href = normalizedHttpUrl(url);
            rendered += actions.escapeHtml(text.slice(cursor, match.index));
            rendered += href
                ? `<a href="${actions.escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${actions.escapeHtml(url)}</a>${actions.escapeHtml(suffix)}`
                : actions.escapeHtml(rawMatch);
            cursor = Number(match.index) + rawMatch.length;
        }
        return rendered + actions.escapeHtml(text.slice(cursor));
    }

    function gitStatusEntries(value) {
        if (Array.isArray(value)) return value;
        if (value && typeof value === 'object') return Object.entries(value).map(([path, status]) => `${status} ${path}`);
        return [];
    }

    // 2026-11-12 thread-style1: Codex-style persistent edited-files list. A new turn resets the
    // backend execution record (and its changes), which used to make this table vanish the moment
    // the next prompt was submitted. Keep the latest turn's change set per thread (memory +
    // localStorage, display only) and keep showing it until a newer turn reports its own edits.
    const SESSION_CHANGES_KEY = 'decisions.thread.changes.v1.';
    const sessionChangesByChat = new Map();

    function compactChangeSet(changes) {
        const files = (Array.isArray(changes.files) ? changes.files : []).slice(0, 200).map((file) => ({
            path: file.path, additions: file.additions, deletions: file.deletions, line_counts_available: file.line_counts_available
        }));
        return { files, additions: changes.additions, deletions: changes.deletions, undone: Boolean(changes.undone), saved_at: Date.now() };
    }

    function sessionTurnChanges() {
        const chatId = Number(context.currentChat?.id || 0);
        const live = context.currentRun?.changes || {};
        if (Array.isArray(live.files) && live.files.length) {
            if (chatId) {
                const saved = compactChangeSet(live);
                sessionChangesByChat.set(chatId, saved);
                try { window.localStorage?.setItem(SESSION_CHANGES_KEY + chatId, JSON.stringify(saved)); } catch (_error) { /* storage optional */ }
            }
            return { changes: live, carried: false };
        }
        // fluid1: server-side carry (execution.last_changes) works across browsers and reloads.
        const serverCarried = context.currentRun?.last_changes;
        if (serverCarried && Array.isArray(serverCarried.files) && serverCarried.files.length && !serverCarried.undone) {
            return { changes: serverCarried, carried: true };
        }
        if (!chatId) return { changes: live, carried: false };
        let saved = sessionChangesByChat.get(chatId);
        if (!saved) {
            try { saved = JSON.parse(window.localStorage?.getItem(SESSION_CHANGES_KEY + chatId) || 'null'); } catch (_error) { saved = null; }
            if (saved) sessionChangesByChat.set(chatId, saved);
        }
        if (!saved || saved.undone || !Array.isArray(saved.files) || !saved.files.length) return { changes: live, carried: false };
        return { changes: saved, carried: true };
    }

    // Environment note (outcome.environment): which DB the run used, whether the project's refresh
    // command (e.g. load_latest_db) ran and when, and whether production was checked. Recorded by
    // the server from the run's own commands; shown as one compact row above the reply footer.
    function environmentNoteHtml() {
        const note = context.currentRun?.outcome?.environment;
        if (!note || typeof note !== 'object') return '';
        const esc = actions.escapeHtml;
        const db = note.database || {};
        const refresh = note.refresh || {};
        const prod = note.production_check || {};
        const parts = [];
        if (db.name || db.engine) {
            const where = db.port ? `${db.host}:${db.port}` : db.host || '';
            parts.push(`<span title="${esc(db.settings_file || '')}"><b>DB</b> ${esc([db.engine, db.name].filter(Boolean).join(' '))}${where ? ` @ ${esc(where)}` : ''} <i class="env-note-scope ${db.scope === 'remote' ? 'warn' : 'ok'}">${esc(db.scope || 'unknown')}</i>${db.settings_module ? ` · ${esc(db.settings_module)}` : ''}</span>`);
        } else if (db.settings_module) {
            parts.push(`<span><b>DB</b> ${esc(db.settings_module)} (not detected)</span>`);
        }
        if (refresh.ran) {
            const failed = refresh.status === 'failed';
            parts.push(`<span><b>Refresh</b> ${esc(refresh.command || '')} <i class="env-note-scope ${failed ? 'bad' : 'ok'}">${failed ? 'failed' : 'ran'} ${esc(messageTime(refresh.at))}</i></span>`);
        } else if (refresh.command) {
            parts.push(`<span><b>Refresh</b> ${esc(refresh.command)} <i class="env-note-scope ${note.support_project ? 'warn' : 'muted'}">not run</i></span>`);
        }
        if (prod.checked) {
            const tone = prod.result === 'failed' || prod.read_only === false ? 'bad' : prod.result === 'passed' ? 'ok' : 'warn';
            parts.push(`<span><b>Production</b> ${esc(prod.how || 'checked')} <i class="env-note-scope ${tone}">${esc(prod.result || 'checked')}${prod.read_only === false ? ', possible write' : ''} ${esc(messageTime(prod.at))}</i></span>`);
        } else if (note.support_project) {
            parts.push('<span><b>Production</b> <i class="env-note-scope warn">not checked</i></span>');
        }
        if (!parts.length) return '';
        return `<div class="turn-environment-note" role="note" aria-label="Run environment" title="${esc(note.summary || '')}">${parts.join('<span class="env-note-sep" aria-hidden="true">·</span>')}</div>`;
    }

    function turnChangesHtml() {
        const { changes, carried } = sessionTurnChanges();
        const files = Array.isArray(changes.files) ? changes.files : [];
        if (!files.length || changes.undone) return '';
        const additions = Number(changes.additions || 0) || files.reduce((sum, f) => sum + Number(f.additions || 0), 0);
        const deletions = Number(changes.deletions || 0) || files.reduce((sum, f) => sum + Number(f.deletions || 0), 0);
        const totalsAvailable = files.every((file) => file.line_counts_available !== false);
        const rows = files
            .map((file) => {
                const path = String(file.path || 'Changed file');
                const diffKey = activityKey(`turn-change-inline:${path}`);
                const isOpen = Boolean(inlineDiffOpenState.get(diffKey));
                const reviewFile = isOpen ? findReviewFile(context, path) : null;
                const inlineHtml = isOpen
                    ? renderCompactInlineDiffHtml(reviewFile, { escapeHtml: actions.escapeHtml })
                    : '';
                return `<tr class="turn-change-row turn-change-row-clickable" data-turn-change-file="${actions.escapeHtml(path)}" role="button" tabindex="0" title="View diff for ${actions.escapeHtml(path)}">
            <td title="${actions.escapeHtml(path)}"><span class="turn-event-file-wrap"><button type="button" class="turn-change-inline-btn${isOpen ? ' is-open' : ''}" data-inline-diff-toggle="${actions.escapeHtml(path)}" data-inline-diff-key="${actions.escapeHtml(diffKey)}" aria-expanded="${isOpen ? 'true' : 'false'}"><span class="turn-change-file-path">${actions.escapeHtml(path)}</span></button><span class="inline-diff-slot" data-inline-diff-slot="${actions.escapeHtml(diffKey)}">${inlineHtml}</span></span></td>
            <td><b>${file.line_counts_available === false ? 'n/a' : `+${Number(file.additions || 0)}`}</b></td>
            <td><i>${file.line_counts_available === false ? 'n/a' : `-${Number(file.deletions || 0)}`}</i></td>
        </tr>`;
            })
            .join('');
        const undoTitle = carried
            ? 'Undo is available only while these edits belong to the latest turn'
            : changes.reversible
            ? 'Restore only the files changed by this turn'
            : 'Undo is unavailable because this turn overlaps changes that already existed';
        const reversible = !carried && changes.reversible;
        return `<section class="turn-changes${carried ? ' turn-changes-carried' : ''}" aria-label="${carried ? 'Files edited earlier in this thread' : 'Files changed by this turn'}">
            <div class="turn-changes-head">
                <button type="button" class="turn-changes-toggle" data-turn-changes-toggle aria-expanded="true"><span class="change-disclosure">›</span><strong>Edited ${files.length} ${files.length === 1 ? 'file' : 'files'}</strong>${totalsAvailable ? `<small><b>+${additions}</b><i>-${deletions}</i></small>` : ''}${carried ? '<span class="turn-changes-note" style="opacity:.6;font-size:.9em">earlier turn</span>' : ''}</button>
                <div class="turn-change-actions"><button type="button" data-turn-undo ${reversible ? '' : 'disabled'} title="${actions.escapeHtml(undoTitle)}">Undo</button>${carried ? '' : '<button type="button" data-turn-review>Review</button>'}</div>
            </div>
            <div class="turn-change-list"><table><thead><tr><th>File</th><th>Added</th><th>Removed</th></tr></thead><tbody>${rows}</tbody></table></div>
        </section>`;
    }

    // Spoken rows linked to replies (spoken_source_row_id -> spoken text); set per render.
    let spokenBySource = new Map();

    function spokenTextForMessage(message) {
        if (!message || message.chat_row_id == null) return '';
        return spokenBySource.get(String(message.chat_row_id)) || '';
    }

    function playSpokenButtonHtml(index) {
        const playIcon = '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M5 3.5v9l7-4.5z"></path></svg>';
        return `<button type="button" class="read-response-button play-spoken-button" data-play-spoken="${index}" aria-label="Play spoken version" title="Play spoken version">${playIcon}</button>`;
    }

    // A reply that ends with a bare "Status: <word>" line: show it as a chip in the footer.
    const STATUS_MARKER = /\n+\s*\**Status:\**\s*(completed|complete|done|failed|blocked|cancelled|canceled|partial|in progress|needs review)\s*\.?\s*$/i;
    function splitStatusMarker(content) {
        const text = String(content || '');
        const match = text.match(STATUS_MARKER);
        if (!match) return { content: text, status: '' };
        return { content: text.slice(0, match.index).trimEnd(), status: match[1].toLowerCase() };
    }
    function statusChipHtml(status) {
        if (!status) return '';
        // Anti-bloat: only show a footer status chip for actionable exceptions, never routine "completed".
        if (/^(?:completed|complete|done)$/i.test(status)) return '';
        const tone = /fail|block|cancel/.test(status) ? 'bad' : 'warn';
        return `<span class="message-status-chip ${tone}" role="status">${actions.escapeHtml(status)}</span>`;
    }
    function messageActionsHtml(message, index, latestAssistant, canReply, status = '') {
        const copyIcon =
            '<svg viewBox="0 0 16 16" aria-hidden="true"><rect x="5" y="5" width="8" height="8" rx="1.5"></rect><path d="M3 10V4.5A1.5 1.5 0 0 1 4.5 3H10"></path></svg>';
        const forkIcon =
            '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="4" cy="3" r="1.5"></circle><circle cx="12" cy="5" r="1.5"></circle><circle cx="12" cy="12" r="1.5"></circle><path d="M4 4.5v3A4.5 4.5 0 0 0 8.5 12h2M5.5 5h5"></path></svg>';
        const replyButton = canReply && message.source_reply_eligible !== false
            && context.currentChat?.has_reply_source && message.chat_row_id != null
            ? `<button type="button" class="source-reply-button" data-source-reply="${index}">Message Client</button>` : '';
        const mouthIcon =
            '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M2 8c2-2.2 4-2.2 6-1.2C10 5.8 12 5.8 14 8c-1.6 2.6-3.8 3.6-6 3.6S3.6 10.6 2 8z"></path><path d="M3.5 8.2h9"></path></svg>';
        const playButton = message.spoken
            ? ''
            : spokenTextForMessage(message) ? playSpokenButtonHtml(index) : '';
        const readButton = latestAssistant && !message.spoken && !playButton
            ? `<button type="button" class="read-response-button" data-read-response="${index}" aria-label="Read response aloud" title="Read response: speak a short spoken version and add it to this thread">${mouthIcon}</button>`
            : playButton;
        return `<footer class="message-footer"><div class="message-actions" aria-label="Response actions"><button type="button" data-copy-message="${index}" aria-label="Copy response" title="Copy response to clipboard">${copyIcon}</button>${readButton}${latestAssistant ? `<button type="button" data-fork-current aria-label="Fork thread" title="Continue from this transcript in a new independent thread. This does not create a Git branch.">${forkIcon}</button>` : ''}${replyButton}</div><div class="message-footer-meta">${statusChipHtml(status)}${turnTimingHtml(message)}</div></footer>`;
    }

    // Incoming threads end with a "ready to send this?" call-out, but only once all work is done:
    // never while a run or workflow is still running, paused at a checkpoint, or ended unsuccessfully.
    // Only the reply that completes the Incoming-created task gets it; later turns use Message Client.
    function clientCalloutHtml(message, index, canReply, messages) {
        if (!canReply || message.source_reply_eligible === false || message.source_reply_sent) return '';
        const chat = context.currentChat;
        if (!chat?.has_reply_source || chat.development?.source_type !== 'incoming_proposal' || message.chat_row_id == null) return '';
        if (messages.slice(0, index).filter((item) => item.role === 'user').length !== 1) return '';
        const run = context.currentRun;
        const status = String(run?.status || '').toLowerCase();
        if (run && (actions.isActiveAgentRun?.(run) || ['initializing', 'queued', 'running', 'waiting', 'paused', 'blocked', 'failed', 'error', 'cancelled', 'canceled', 'stopped', 'held'].includes(status))) return '';
        return `<div class="client-reply-callout-slot" data-client-callout="${index}"></div>`;
    }

    function skillIconSvg() {
        return '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M6.25 2.5h3.5v2.25H12v3.5H9.75v2.25h-3.5V8.25H4v-3.5h2.25z"></path><path d="M6.25 4.75h3.5v3.5h-3.5z"></path></svg>';
    }

    function skillDisplayName(skillId) {
        const skill = context.skills.find((item) => String(item.id) === String(skillId));
        return String(skill?.name || skillId || 'Skill');
    }

    function messageSkillIconsHtml(message) {
        const skills = Array.isArray(message.skills) ? message.skills : [];
        if (!skills.length) return '';
        return `<div class="message-skill-icons" aria-label="Skills used for this request">${skills
            .map((skill) => {
                const id = typeof skill === 'string' ? skill : skill?.id;
                const label = typeof skill === 'object' && skill?.name ? skill.name : skillDisplayName(id);
                return `<span class="message-skill-icon" title="${actions.escapeHtml(label)}" aria-label="${actions.escapeHtml(label)}">${skillIconSvg()}</span>`;
            })
            .join('')}</div>`;
    }

    function ticketMovePresentation(message) {
        const content = String(message?.content || '').trim();
        let match = content.match(/^Ticket created in\s+(.+?)\.$/i);
        if (match) return { from: '', to: match[1], created: true };
        match = content.match(/^I've added a ticket in\s+(.+?)\.$/i);
        if (match) return { from: '', to: match[1], created: true };
        match = content.match(/^Ticket moved:\s*(.+?)\s+to\s+(.+?)\.$/i);
        if (match) return { from: match[1], to: match[2] };
        match = content.match(/^I moved the ticket from\s+(.+?)\s+to\s+(.+?)\.$/i);
        if (match) return { from: match[1], to: match[2] };
        match = content.match(/^Ticket moved to\s+(.+?)(?:\s+after workflow completion)?\.$/i);
        if (match) return { from: '', to: match[1] };
        match = content.match(/^I moved the ticket to\s+(.+?)\.$/i);
        if (match) return { from: '', to: match[1] };
        match = content.match(/^Ticket #\d+\s+"[\s\S]+?"(?:\s+on board\s+"[^"]+")?\s+was moved(?:\s+from\s+"([^"]+)")?\s+to lane\s+"([^"]+)"\.$/i);
        if (match) return { from: match[1] || '', to: match[2] };
        match = content.match(/^Ticket #\d+\s+"[\s\S]+?"(?:\s+on board\s+"[^"]+")?\s+advanced to lane\s+"([^"]+)"\s+after the board workflow completed\.$/i);
        return match ? { from: '', to: match[1] } : null;
    }

    function ticketMoveHtml(message, move) {
        const label = move.created
            ? `<span>Ticket created in</span> <strong>${actions.escapeHtml(move.to)}</strong>`
            : move.from
            ? `<span>Moved:</span> <strong>${actions.escapeHtml(move.from)}</strong> <span aria-hidden="true">→</span> <strong>${actions.escapeHtml(move.to)}</strong>`
            : `<span>Moved to</span> <strong>${actions.escapeHtml(move.to)}</strong>`;
        const timestamp = messageTime(message.timestamp);
        return `<article class="studio-message thread-event"><div class="thread-status-event"><span class="thread-status-dot" aria-hidden="true"></span>${label}${timestamp ? `<time>${actions.escapeHtml(timestamp)}</time>` : ''}</div></article>`;
    }

    function readablePlanBrief(content) {
        if (!content.startsWith('[TICKET WORKFLOW BRIEF]\n')) return content;
        const notes = content.match(/\nTicket notes:\n(\{[^\n]+\})/);
        if (!notes) return content;
        try {
            const { plan_build: plan, original_digest: digest } = JSON.parse(notes[1]);
            const sources = plan?.task?.source_item_ids;
            if (!/^[a-f0-9]{64}$/.test(digest || '') || plan?.version !== 1
                || !Number.isInteger(plan.workspace_id) || !Array.isArray(sources)
                || !sources.length || !sources.every(id => Number.isInteger(id) && Number.isInteger(plan.expected_revisions?.[id]))) return content;
            const refs = sources.map(id => `item #${id} (revision ${plan.expected_revisions[id]})`).join(', ');
            const readable = content.replace(notes[0], `\nPlan #${plan.workspace_id} sources: ${refs}.`);
            const criteria = plan.task.acceptance_criteria;
            if (!Array.isArray(criteria) || !criteria.length || !criteria.every(value => typeof value === 'string')) return readable;
            return readable.replace('- Complete the requested ticket and report the evidence.', criteria.map(value => `- ${value}`).join('\n'));
        } catch {
            return content;
        }
    }

    function userMessagePresentation(message) {
        const marker = '\n\nFocused context for this turn:\n\n';
        const source = splitProposalSourceContext(message.content);
        const content = readablePlanBrief(source.content);
        const markerIndex = content.indexOf(marker);
        const skills = Array.isArray(message.skills) ? [...message.skills] : [];
        if (markerIndex < 0) return { content, skills, evidence: source.evidence };
        const generatedSkillBlock =
            /\[Skill:\s*[^\]]+\]\s*\nUse the installed skill "([^"]+)" for this turn\. Read it with read_harness_skill before acting, then follow its instructions for this request\./g;
        const context = content.slice(markerIndex + marker.length);
        let matched = false;
        const remainingContext = context
            .replace(generatedSkillBlock, (_, skillId) => {
                matched = true;
                if (!skills.includes(skillId)) skills.push(skillId);
                return '';
            })
            .replace(/\n{3,}/g, '\n\n')
            .trim();
        if (!matched) return { content, skills, evidence: source.evidence };
        return {
            content: content.slice(0, markerIndex) + (remainingContext ? `${marker}${remainingContext}` : ''),
            skills, evidence: source.evidence
        };
    }

    function sourceEvidenceHtml(evidence, key) {
        if (!evidence?.length) return '';
        const rows = evidence.map(row => {
            const who = row.sender_name || (row.direction === 'outbound' ? 'Developer reply' : 'Source message');
            const date = row.sent_at ? new Date(row.sent_at) : null;
            const when = date && !Number.isNaN(date.getTime()) ? date.toLocaleString([], {dateStyle:'medium', timeStyle:'short'}) : '';
            const body = row.body || row.caption || row.transcript || '';
            const transcript = row.transcript && row.transcript !== body ? `<p>${actions.escapeHtml(row.transcript)}</p>` : '';
            return `<section class="thread-source-context-message"><div><strong>${actions.escapeHtml(who)}</strong>${when ? `<time>${actions.escapeHtml(when)}</time>` : ''}</div><p>${actions.escapeHtml(body)}</p>${transcript}</section>`;
        }).join('');
        return `<details class="turn-activity-disclosure thread-source-context" data-activity-key="${actions.escapeHtml(activityKey(`source:${key}`))}"><summary>Source context (${evidence.length} messages)<span class="turn-activity-chevron" aria-hidden="true">›</span></summary><div class="thread-source-context-messages">${rows}</div></details>`;
    }

    function turnEventIconSvg(kind) {
        return toolIconSvg(kind);
    }

    function turnEventKind(event) {
        return classifyToolKind(event, turnCommand(event));
    }

    function turnEventAgentName(event) {
        const metadata = event?.metadata || {};
        const explicit = metadata.agent_name || metadata.reviewer_name || metadata.subagent_name;
        if (explicit) return String(explicit);
        const signal = String(metadata.tool_name || event?.tool_name || event?.title || '').toLowerCase();
        if (/tdd/.test(signal)) return 'TDD guide';
        if (/security/.test(signal)) return 'Security reviewer';
        if (/review/.test(signal)) return 'Code reviewer';
        if (/development_agent|cursor_agent/.test(signal)) {
            if (/cursor/.test(signal) || /cursor/i.test(String(event?.title || event?.agent_name || ''))) {
                return 'Cursor';
            }
            return 'Development agent';
        }
        if (/tool_compiler/.test(signal)) return 'Tool builder';
        return String(event?.title || 'Development agent');
    }

    // ---- Dev-agent approval card (tool, action, argument diff, Approve / Deny, expiry) ----
    function approvalValue(value) {
        if (value == null || value === '') return '—';
        if (typeof value === 'object') return value.dateTime || value.date || JSON.stringify(value);
        return String(value);
    }
    function approvalDiffHtml(details) {
        const d = details || {};
        const before = d.before && typeof d.before === 'object' ? d.before : null;
        const after = d.after && typeof d.after === 'object' ? d.after : null;
        if (before || after) {
            const keys = Array.from(new Set([...Object.keys(before || {}), ...Object.keys(after || {})])).filter((k) => !['htmlLink', 'status'].includes(k));
            const rows = keys.map((k) => {
                const b = before ? approvalValue(before[k]) : '';
                const a = after ? (k in after ? approvalValue(after[k]) : (before ? '(unchanged)' : '—')) : '(removed)';
                const changed = before && after && k in after && b !== a;
                return `<tr class="${changed ? 'changed' : ''}"><th>${actions.escapeHtml(k)}</th>${before ? `<td>${actions.escapeHtml(b)}</td>` : ''}${after || before ? `<td>${actions.escapeHtml(after ? a : '(will be removed)')}</td>` : ''}</tr>`;
            }).join('');
            const head = `<tr><th></th>${before ? '<th>Current</th>' : ''}<th>${after ? (before ? 'Proposed' : 'New') : 'After'}</th></tr>`;
            return `<table class="dev-approval-diff">${head}${rows}</table>`;
        }
        const rest = Object.entries(d).filter(([k]) => !['provider', 'action'].includes(k) && !k.startsWith('_'));
        if (!rest.length) return '';
        return `<table class="dev-approval-diff">${rest.map(([k, v]) => `<tr><th>${actions.escapeHtml(k)}</th><td>${actions.escapeHtml(approvalValue(v))}</td></tr>`).join('')}</table>`;
    }
    function workflowReplyDetailsHtml(req) {
        const details = req.details || {};
        const delivery = details.delivery || {};
        const target = delivery.resolved_target || {};
        const workflow = details.workflow || {};
        const join = (value) => Array.isArray(value) ? value.join(', ') : String(value || '');
        const destination = join(target.to || delivery.recipient || target.jid);
        const rows = [
            ['Workflow run', workflow.run_id], ['Ticket', details.ticket_id],
            ['Channel', details.channel], ['From', target.from], ['To', destination],
            ['Cc', join(target.cc)], ['Subject', target.subject || delivery.subject],
            ['Thread', target.thread_id || target.jid || delivery.thread_id],
            ['Jira issue', details.channel === 'jira' ? delivery.source_url : null],
        ].filter(([, value]) => value !== undefined && value !== null && value !== '');
        const id = `closing-reply-${req.request_id}`;
        return `<table class="dev-approval-diff">${rows.map(([label, value]) => `<tr><th>${actions.escapeHtml(label)}</th><td>${actions.escapeHtml(String(value))}</td></tr>`).join('')}</table>
            <label for="${actions.escapeHtml(id)}">Reply</label>
            <textarea id="${actions.escapeHtml(id)}" class="dev-closing-reply-body" rows="6" readonly>${actions.escapeHtml(String(details.body || ''))}</textarea>`;
    }
    function approvalCardHtml(req) {
        const managedReply = req.tool === 'reply_delivery' && req.details?.workflow && typeof req.details.workflow === 'object';
        const reviewUnavailable = managedReply && req.review_unavailable === true;
        const reason = managedReply && !reviewUnavailable ? req.details.delivery_outcome?.reason : '';
        const status = String(req.status || 'pending').toLowerCase();
        const expires = req.expires_at ? new Date(req.expires_at) : null;
        const expired = status === 'pending' && expires && expires.getTime() < Date.now();
        const shown = expired ? 'expired' : status;
        const labels = { pending: 'Waiting for you', approved: 'Approved', consumed: 'Approved and done', denied: 'Denied', expired: 'Expired' };
        const label = reviewUnavailable ? 'Review unavailable' : (managedReply ? { ...labels, sending: 'Sending reply', sent: 'Reply sent', unconfirmed: 'Send not confirmed', rejected: 'Reply not sent' } : labels)[shown] || shown;
        const title = managedReply ? `Closing reply · ${{ email: 'Email', mailshot: 'Mailshot', whatsapp: 'WhatsApp', telegram: 'Telegram', jira: 'Jira' }[req.action] || req.action || ''}` : `${req.tool || 'tool'} · ${req.action || ''}`;
        const when = expires ? expires.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';
        const buttons = shown === 'pending' && !reviewUnavailable
            ? `<div class="dev-approval-actions"><button type="button" class="dev-approval-approve" data-dev-approval-action="approve" data-request-id="${actions.escapeHtml(req.request_id)}">Approve</button><button type="button" class="dev-approval-deny" data-dev-approval-action="deny" data-request-id="${actions.escapeHtml(req.request_id)}">Deny</button><small>Expires ${actions.escapeHtml(when)}</small></div>`
            : '';
        return `<div class="turn-activity-block dev-approval-card${managedReply ? ' dev-closing-reply' : ''} status-${actions.escapeHtml(shown)}" data-dev-approval="${actions.escapeHtml(req.request_id)}"${managedReply && req.action === 'telegram' ? ' data-telegram-closing-reply' : ''} role="group" aria-label="Approval request">
            <div class="dev-approval-head"><strong>${actions.escapeHtml(title)}</strong><span class="dev-approval-status">${actions.escapeHtml(label)}</span></div>
            <p class="dev-approval-summary"${reason ? ' role="status"' : ''}>${actions.escapeHtml(reason || req.summary || '')}</p>
            ${reviewUnavailable ? '<p class="dev-approval-summary" role="status">Complete reply review is unavailable. Refresh before approving.</p>' : managedReply ? workflowReplyDetailsHtml(req) : approvalDiffHtml(req.details)}
            ${buttons}
        </div>`;
    }
    function ticketGoApprovalHtml(chat) {
        const signoff = chat?.development?.client_signoff || context.controlState?.controls?.client_signoff || null;
        if (signoff && signoff.pending === true) {
            const ticketId = signoff.ticket_id || context.controlState?.controls?.ticket_id || chat?.development?.ticket_id || '';
            const who = String(signoff.sender || 'Client').trim();
            const quote = String(signoff.text || '').trim();
            const title = ticketId ? `Ticket #${ticketId} · Client sign-off` : 'Client sign-off';
            const summary = quote ? `${who}: "${quote}". Move this ticket to Done?` : 'Client acknowledged completion. Move this ticket to Done?';
            return `<article class="studio-message"><div class="turn-activity-block dev-approval-card status-pending" data-ticket-signoff-card role="group" aria-label="Confirm move ticket to Done">
                <div class="dev-approval-head"><strong>${actions.escapeHtml(title)}</strong><span class="dev-approval-status">Confirm close</span></div>
                <p class="dev-approval-summary">${actions.escapeHtml(summary)}</p>
                <div class="dev-approval-actions"><button type="button" class="dev-approval-approve" data-ticket-signoff-action="close" data-chat-id="${actions.escapeHtml(String(chat.id || ''))}">Move to Done</button><button type="button" class="dev-approval-deny" data-ticket-signoff-action="dismiss" data-chat-id="${actions.escapeHtml(String(chat.id || ''))}">Keep open</button></div>
            </div></article>`;
        }
        const exec = context.controlState?.controls?.execution || context.controlState?.execution || context.currentExecution || chat?.development?.execution || {};
        const liveStatus = String(context.currentExecution?.status || '').toLowerCase();
        if (['initializing', 'running', 'completed', 'completed_noop'].includes(liveStatus)) return '';
        const status = String(exec.status || '').toLowerCase();
        const ticketId = exec.outcome?.waiting_ticket_id || context.controlState?.controls?.ticket_id || chat?.development?.ticket_id || '';
        if (status === 'waiting') {
            const waitingFor = String(exec.outcome?.waiting_for || '').toLowerCase();
            const summary = String(exec.summary || '');
            if (waitingFor !== 'owner_go' && !/waiting on owner['’]s go/i.test(summary)) return '';
            const title = ticketId ? `Ticket #${ticketId} · Ready to start` : 'Ticket ready to start';
            return `<article class="studio-message"><div class="turn-activity-block dev-approval-card status-pending" data-ticket-go-card role="group" aria-label="Approve ticket start">
                <div class="dev-approval-head"><strong>${actions.escapeHtml(title)}</strong><span class="dev-approval-status">Waiting for you</span></div>
                <p class="dev-approval-summary">Approve and start this ticket to run the development agent.</p>
                <div class="dev-approval-actions"><button type="button" class="dev-approval-approve" data-ticket-go-approve data-chat-id="${actions.escapeHtml(String(chat.id || ''))}">Accept and start</button></div>
            </div></article>`;
        }
        const cancelledRun = context.currentWorkflowRun;
        const cancelledWorkflowRun = Boolean(cancelledRun && Number(cancelledRun.chat_id) === Number(chat.id)
            && ['cancelled', 'canceled'].includes(String(cancelledRun.status || '').toLowerCase()));
        if ((status === 'failed' || (cancelledWorkflowRun && !['initializing', 'queued', 'running', 'waiting'].includes(status))) && ticketId) {
            const ticketLane = String(
                context.controlState?.controls?.ticket_lane
                || context.controlState?.ticket_lane
                || chat?.development?.board_ticket_lane
                || ''
            ).trim().toLowerCase();
            if (/^(archived|done|complete|completed|closed|cancelled|canceled)\b/.test(ticketLane)) {
                return '';
            }
            const detail = String(exec.error || exec.summary || 'The previous run did not finish.').trim();
            return `<article class="studio-message"><div class="turn-activity-block dev-approval-card status-pending" data-ticket-retry-card role="group" aria-label="Retry failed ticket">
                <div class="dev-approval-head"><strong>${actions.escapeHtml(`Ticket #${ticketId} · Stopped early`)}</strong><span class="dev-approval-status">Needs retry</span></div>
                <p class="dev-approval-summary">${actions.escapeHtml(detail)}</p>
                <div class="dev-approval-actions"><button type="button" class="dev-approval-approve" data-ticket-retry-btn data-chat-id="${actions.escapeHtml(String(chat.id || ''))}" data-ticket-id="${actions.escapeHtml(String(ticketId))}">Retry ticket #${actions.escapeHtml(String(ticketId))}</button></div>
            </div></article>`;
        }
        return '';
    }
    if (!window.__decisionsDevApprovalBound) {
        window.__decisionsDevApprovalBound = true;
        const internalToken = () => (typeof token === 'function' ? token() : token) || document.querySelector('meta[name="decisionsai-internal-api-token"]')?.content || '';
        const refreshing = new Set();
        window.setInterval(() => {
            if (document.hidden) return;
            const cards = document.querySelectorAll('[data-telegram-closing-reply]:is(.status-sending,.status-unconfirmed)');
            for (const card of cards) {
                const id = card.dataset.devApproval;
                if (refreshing.has(id)) continue;
                refreshing.add(id);
                fetch(`/api/dev-approvals/${encodeURIComponent(id)}`, {
                    credentials: 'same-origin', headers: { 'X-DecisionsAI-Internal-Token': internalToken() },
                }).then(response => response.ok ? response.json() : null).then(data => {
                    if (card.isConnected && data?.request_id === id && !card.classList.contains(`status-${data.status}`)) {
                        card.outerHTML = approvalCardHtml(data);
                    }
                }).catch(() => {}).finally(() => refreshing.delete(id));
            }
        }, 2500);
        document.addEventListener('click', async (e) => {
            const signoffButton = e.target.closest?.('[data-ticket-signoff-action]');
            if (signoffButton) {
                e.preventDefault();
                const chatId = signoffButton.dataset.chatId;
                const action = signoffButton.dataset.ticketSignoffAction === 'dismiss' ? 'dismiss' : 'close';
                if (!chatId || signoffButton.disabled) return;
                const card = signoffButton.closest('[data-ticket-signoff-card]');
                card?.querySelectorAll('button').forEach((b) => { b.disabled = true; });
                const headers = { 'Content-Type': 'application/json', 'X-Decisions-User-Action': 'click' };
                const tok = internalToken();
                if (tok) headers['X-DecisionsAI-Internal-Token'] = tok;
                try {
                    const resp = await fetch(`/api/workflows/studio/tasks/${encodeURIComponent(chatId)}/confirm-close`, {
                        method: 'POST', headers, credentials: 'same-origin', body: JSON.stringify({ action }),
                    });
                    const data = await resp.json().catch(() => ({}));
                    if (resp.ok && data.success) {
                        if (context.currentChat?.development?.client_signoff) context.currentChat.development.client_signoff.pending = false;
                        if (context.controlState?.controls?.client_signoff) context.controlState.controls.client_signoff.pending = false;
                        if (card) {
                            card.classList.remove('status-pending');
                            card.classList.add('status-approved');
                            const s = card.querySelector('.dev-approval-status');
                            if (s) s.textContent = action === 'close' ? 'Moved to Done' : 'Kept open';
                            card.querySelector('.dev-approval-actions')?.remove();
                        }
                        if (typeof actions.refreshThread === 'function') actions.refreshThread();
                    } else {
                        card?.querySelectorAll('button').forEach((b) => { b.disabled = false; });
                        const s = card?.querySelector('.dev-approval-status');
                        if (s) s.textContent = data.detail || 'Could not update ticket';
                    }
                } catch (_) {
                    card?.querySelectorAll('button').forEach((b) => { b.disabled = false; });
                }
                return;
            }
            const retryButton = e.target.closest?.('[data-ticket-retry-btn]');
            if (retryButton) {
                e.preventDefault();
                const chatId = retryButton.dataset.chatId;
                const ticketId = retryButton.dataset.ticketId;
                if (!chatId || !ticketId || retryButton.disabled) return;
                const card = retryButton.closest('[data-ticket-retry-card]');
                retryButton.disabled = true;
                retryButton.textContent = 'Retrying…';
                const headers = { 'Content-Type': 'application/json', 'X-Decisions-User-Action': 'click' };
                const tok = internalToken();
                if (tok) headers['X-DecisionsAI-Internal-Token'] = tok;
                try {
                    const resp = await fetch(`/api/workflows/studio/tasks/${encodeURIComponent(chatId)}/messages`, {
                        method: 'POST', headers, credentials: 'same-origin',
                        body: JSON.stringify({ message: `Retry ticket #${ticketId}` }),
                    });
                    const data = await resp.json().catch(() => ({}));
                    if (resp.ok && data.success !== false) {
                        const nextStatus = data.execution?.status || 'initializing';
                        if (context.controlState?.controls?.execution) context.controlState.controls.execution.status = nextStatus;
                        if (context.controlState?.execution) context.controlState.execution.status = nextStatus;
                        if (context.currentExecution) context.currentExecution.status = nextStatus;
                        if (card) {
                            card.classList.remove('status-pending');
                            card.classList.add('status-approved');
                            const s = card.querySelector('.dev-approval-status');
                            if (s) s.textContent = 'Retrying';
                            retryButton.closest('.dev-approval-actions')?.remove();
                        }
                        if (typeof actions.refreshThread === 'function') actions.refreshThread();
                    } else {
                        retryButton.disabled = false;
                        retryButton.textContent = `Retry ticket #${ticketId}`;
                        const s = card?.querySelector('.dev-approval-status');
                        if (s) s.textContent = data.detail || 'Could not retry ticket';
                    }
                } catch (_) {
                    retryButton.disabled = false;
                    retryButton.textContent = `Retry ticket #${ticketId}`;
                }
                return;
            }
            const goButton = e.target.closest?.('[data-ticket-go-approve]');
            if (goButton) {
                e.preventDefault();
                const chatId = goButton.dataset.chatId;
                if (!chatId || goButton.disabled) return;
                const card = goButton.closest('[data-ticket-go-card]');
                goButton.disabled = true;
                goButton.textContent = 'Starting…';
                const headers = { 'Content-Type': 'application/json', 'X-Decisions-User-Action': 'click' };
                const tok = internalToken();
                if (tok) headers['X-DecisionsAI-Internal-Token'] = tok;
                try {
                    const resp = await fetch(`/api/workflows/studio/tasks/${encodeURIComponent(chatId)}/approve-go`, {
                        method: 'POST', headers, credentials: 'same-origin', body: '{}',
                    });
                    const data = await resp.json().catch(() => ({}));
                    if (resp.ok && data.success) {
                        const nextStatus = data.execution?.status || 'initializing';
                        if (context.controlState?.controls?.execution) context.controlState.controls.execution.status = nextStatus;
                        if (context.controlState?.execution) context.controlState.execution.status = nextStatus;
                        if (context.currentExecution) context.currentExecution.status = nextStatus;
                        if (card) {
                            card.classList.remove('status-pending');
                            card.classList.add('status-approved');
                            const s = card.querySelector('.dev-approval-status');
                            if (s) s.textContent = 'Started';
                            goButton.closest('.dev-approval-actions')?.remove();
                        }
                        if (typeof actions.refreshThread === 'function') actions.refreshThread();
                    } else {
                        goButton.disabled = false;
                        goButton.textContent = 'Accept and start';
                        const s = card?.querySelector('.dev-approval-status');
                        if (s) s.textContent = data.detail || 'Could not start ticket';
                    }
                } catch (_) {
                    goButton.disabled = false;
                    goButton.textContent = 'Accept and start';
                }
                return;
            }
            const button = e.target.closest?.('[data-dev-approval-action]');
            if (!button) return;
            e.preventDefault();
            const card = button.closest('[data-dev-approval]');
            const id = button.dataset.requestId;
            const verb = button.dataset.devApprovalAction === 'approve' ? 'approve' : 'deny';
            card?.querySelectorAll('button').forEach((b) => { b.disabled = true; });
            const headers = { 'Content-Type': 'application/json', 'X-Decisions-User-Action': 'click' };
            const tok = internalToken();
            if (tok) headers['X-DecisionsAI-Internal-Token'] = tok;
            try {
                const resp = await fetch(`/api/dev-approvals/${encodeURIComponent(id)}/${verb}`, { method: 'POST', headers, credentials: 'same-origin', body: '{}' });
                const data = await resp.json().catch(() => ({}));
                if (resp.ok && card) card.outerHTML = approvalCardHtml(data);
                else if (card) {
                    card.querySelectorAll('button').forEach((b) => { b.disabled = false; });
                    const s = card.querySelector('.dev-approval-status');
                    if (s) s.textContent = data.detail || 'Could not save your choice';
                }
            } catch (_) {
                card?.querySelectorAll('button').forEach((b) => { b.disabled = false; });
            }
        });
    }

    function turnEventPresentation(event) {
        const approvalRequest = event?.metadata?.approval_request;
        if (approvalRequest && approvalRequest.request_id) {
            return { kind: 'approval', approval: approvalRequest, running: false, failed: false, title: '', preview: '', detail: '', status: approvalRequest.status || 'pending' };
        }
        const type = String(event?.event_type || '').toLowerCase();
        const status = String(event?.status || '').toLowerCase();
        if (type === 'turn_steered') {
            const detail = String(event.detail || event.summary || '').trim();
            return detail
                ? {
                      kind: 'guidance',
                      title: 'Instruction updated',
                      preview: String(event.title || 'Applied new guidance'),
                      detail,
                      status: 'updated',
                      failed: false
                  }
                : null;
        }
        if (!['tool_started', 'tool_completed', 'tool_failed', 'tool_waiting'].includes(type)) return null;
        const failed = type === 'tool_failed' || status === 'failed';
        const running = type === 'tool_started' && !failed;
        const waiting = type === 'tool_waiting' || status === 'waiting';
        const shellFailure = isRoutineShellStep(event) && failed;
        const kind = shellFailure ? 'commands' : turnEventKind(event);
        const command = turnCommand(event);
        const rawSummary = String(event?.summary || event?.title || '').trim();
        const summary = (() => {
            let text = rawSummary;
            if (!text) return '';
            text = text.replace(/^Project\s+CLI\s+backend:\s*\S+\s*/i, '');
            text = text.replace(/^Project:\s*\d+\s*/i, '');
            text = text.replace(/^Status:\s*(?:completed|failed|running|waiting)\s*/i, '');
            text = text.replace(/^100%\s*done\.?\s*/i, '');
            text = text.replace(/\b(?:context_packet|execution_contract|negative_space_plan|completion_manifest|coverage_ledger_audit|negative_space_audit)\s*:\s*/gi, '');
            text = text.replace(/\{[^{}]*"(?:objective|inventory|verdict)"[\s\S]*$/i, '');
            text = text.replace(/\[truncated for safety\]/gi, '');
            text = text.replace(/`[^`]*\/[^`]*`/g, '');
            text = text.replace(/\s+/g, ' ').replace(/^[\s.:,-]+|[\s,:;-]+$/g, '');
            if (!text) return '';
            const sentences = text.split(/(?<=[.!?])\s+/).filter(Boolean);
            let compact = sentences.slice(0, 2).join(' ') || text;
            if (compact.length > 180) {
                compact = compact.slice(0, 177).replace(/\s+\S*$/, '').replace(/[ ,;:-]+$/, '') + '...';
            }
            return compact;
        })();
        let detail = String(event?.detail || '').trim();
        let preview = summary;
        let stateLabel = waiting ? 'needs attention' : failed ? 'failed' : running ? 'running' : 'done';
        let title = friendlyToolLabel(kind, {
            running,
            failed,
            waiting,
            agentName: kind === 'agent' || kind === 'swarm' ? turnEventAgentName(event) : '',
        });
        if (kind === 'agent') {
            if (!running && !waiting) title += agentIdentitySuffix(event);
            if (String(event?.metadata?.tool_name || '').toLowerCase() === 'development_agent') preview = '';
        } else if (kind === 'tests' || kind === 'commands' || kind === 'git') {
            preview = command || summary;
            if (shellFailure) {
                preview = command || '';
                detail = [command, String(event?.detail || event?.summary || '').trim()].filter(Boolean).join('\n\n');
            }
        }
        if (!shellFailure && (detail === preview || detail === command)) detail = '';
        const files = kind === 'edits' && Array.isArray(event?.metadata?.files) ? event.metadata.files : [];
        const screenshots = extractVisualReceipts(event);
        const safetyBadge = detectBlastRadiusBadge({ command, detail, files });
        return {
            kind,
            title,
            preview,
            detail,
            status: stateLabel,
            failed,
            running,
            waiting,
            files,
            screenshots,
            safetyBadge
        };
    }

    function turnEventFilesHtml(files) {
        if (!files.length) return '';
        return `<span class="turn-event-files">${files.map((file) => {
            const path = String(file.path || 'Changed file');
            const diffKey = activityKey(`inline-diff:${path}`);
            const isOpen = Boolean(inlineDiffOpenState.get(diffKey));
            const reviewFile = isOpen ? findReviewFile(context, path) : null;
            const inlineHtml = isOpen
                ? renderCompactInlineDiffHtml(reviewFile, { escapeHtml: actions.escapeHtml })
                : '';
            return `<span class="turn-event-file-wrap"><button type="button" class="turn-event-file turn-event-file-btn${isOpen ? ' is-open' : ''}" data-inline-diff-toggle="${actions.escapeHtml(path)}" data-inline-diff-key="${actions.escapeHtml(diffKey)}" aria-expanded="${isOpen ? 'true' : 'false'}" title="Toggle inline diff for ${actions.escapeHtml(path)}"><span>${actions.escapeHtml(path)}</span><small><b>+${Number(file.additions || 0)}</b><i>-${Number(file.deletions || 0)}</i></small></button><span class="inline-diff-slot" data-inline-diff-slot="${actions.escapeHtml(diffKey)}">${inlineHtml}</span></span>`;
        }).join('')}</span>`;
    }

const ROUTINE_SHELL_TOOLS = new Set(['bash', 'sh', 'zsh', 'shell', 'run_shell', 'shell_command', 'run_terminal_cmd', 'terminal', 'exec', 'exec_command', 'run_command', 'command']);
    /** Display-only: routine shell/bash tool steps are hidden from the thread readout (failures still shown collapsed). */
    function isRoutineShellStep(event) {
        const type = String(event?.event_type || '').toLowerCase();
        if (!type.startsWith('tool_')) return false;
        const name = String(event?.metadata?.tool_name || event?.tool_name || '').toLowerCase().trim();
        return ROUTINE_SHELL_TOOLS.has(name);
    }
    function isFailedStep(event) {
        return String(event?.event_type || '').toLowerCase() === 'tool_failed' || String(event?.status || '').toLowerCase() === 'failed';
    }

    const HARNESS_LABELS = { pi: 'Pi', codex: 'Codex', cursor: 'Cursor', claude_code: 'Claude Code', claude: 'Claude Code', opencode: 'OpenCode', gemini: 'Gemini CLI', aider: 'Aider' };
    function harnessLabel(value) {
        const key = String(value || '').trim().toLowerCase();
        if (!key) return '';
        return HARNESS_LABELS[key] || key.replace(/[_-]+/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
    }

    function isWorkerLifecycleEvent(event) {
        const metadata = event?.metadata || {};
        const toolName = String(metadata.tool_name || event?.tool_name || '').toLowerCase();
        return ['development_agent', 'cursor_agent'].includes(toolName) && (metadata.worker_lifecycle || String(metadata.call_id || '').startsWith('worker:'));
    }

    // One completion line per job: fold harness-worker start/end rows into the outer development-agent row.
    function mergeWorkerLifecycleEvents(events) {
        const list = Array.isArray(events) ? events : [];
        const outer = list.find((event) => String(event?.metadata?.tool_name || event?.tool_name || '').toLowerCase() === 'development_agent' && !isWorkerLifecycleEvent(event));
        if (!outer) return list;
        const workers = list.filter(isWorkerLifecycleEvent);
        if (!workers.length && !outer.metadata?.harness && !outer.metadata?.model) return list;
        const worker = workers[workers.length - 1] || {};
        const wm = worker.metadata || {};
        const om = outer.metadata || {};
        const merged = { ...outer, metadata: { ...om, worker_name: om.worker_name || wm.agent_name || wm.title || '', harness: om.harness || wm.harness || String(wm.call_id || '').replace(/^worker:/, ''), model: om.model || wm.model || '' } };
        return list.filter((event) => !isWorkerLifecycleEvent(event)).map((event) => (event === outer ? merged : event));
    }

    function agentIdentitySuffix(event) {
        const metadata = event?.metadata || {};
        const parts = [];
        const worker = String(metadata.worker_name || '').trim();
        if (worker && worker !== turnEventAgentName(event)) parts.push(worker);
        const harness = harnessLabel(metadata.harness);
        if (harness) parts.push(`harness: ${harness}`);
        const rawModel = String(metadata.model || '').trim();
        if (rawModel && rawModel.toLowerCase() !== 'auto') parts.push(`model: ${shortModelName(rawModel)}`);
        return parts.length ? ` (${parts.join(', ')})` : '';
    }

    /** Display-only: fold consecutive identical status rows (same kind, title, state) into one row with a count. */
    function collapseRepeatedEventItems(acc, item) {
        const prev = acc[acc.length - 1];
        const same = prev && item.kind !== 'approval' && prev.kind === item.kind && prev.baseTitle === item.title
            && prev.status === item.status && !item.failed && !prev.failed && !item.detail && !prev.detail;
        if (!same) {
            acc.push({ ...item, baseTitle: item.title, repeat: 1, files: [...(item.files || [])] });
            return acc;
        }
        prev.repeat += 1;
        prev.title = `${prev.baseTitle} ×${prev.repeat}`;
        if (item.preview) prev.preview = item.preview;
        (item.files || []).forEach((file) => {
            const hit = prev.files.find((f) => f.path === file.path);
            if (hit) {
                hit.additions = Number(hit.additions || 0) + Number(file.additions || 0);
                hit.deletions = Number(hit.deletions || 0) + Number(file.deletions || 0);
            } else prev.files.push({ ...file });
        });
        return acc;
    }

    function renderTurnEventItemHtml(item, active) {
        if (item.kind === 'approval') return approvalCardHtml(item.approval);
        const classes = `turn-activity-block turn-event-row event-${item.kind}${item.failed ? ' failed' : ''}${item.running ? ' running' : ''}${active ? ' active-turn-action' : ''}`;
        const testBadge = ['commands', 'tests'].includes(item.kind)
            ? parseTestSummaryBadge(`${item.preview || ''}\n${item.detail || ''}`)
            : null;
        const badgeHtml = testBadge
            ? `<span class="test-pill ${testBadge.ok ? 'is-pass' : 'is-fail'}">${actions.escapeHtml(testBadge.label)}</span>`
            : '';
        const safetyHtml = item.safetyBadge
            ? `<span class="safety-pill" title="High-impact action">${actions.escapeHtml(item.safetyBadge.label)}</span>`
            : '';
        const receiptsHtml = Array.isArray(item.screenshots) && item.screenshots.length
            ? `<div class="visual-receipt-strip">${item.screenshots
                .slice(0, 4)
                .map(
                    (shot) =>
                        `<button type="button" class="visual-receipt-thumb" data-visual-receipt-url="${actions.escapeHtml(shot.url)}" data-visual-receipt-label="${actions.escapeHtml(shot.label)}"><img src="${actions.escapeHtml(shot.url)}" alt="${actions.escapeHtml(shot.label)}"><span>${actions.escapeHtml(shot.label)}</span></button>`
                )
                .join('')}</div>`
            : '';
        const subParts = [
            item.preview && item.preview !== item.title
                ? `<span class="turn-event-preview${['commands', 'tests', 'git'].includes(item.kind) ? ' code' : ''}">${actions.escapeHtml(item.preview)}</span>`
                : '',
            turnEventFilesHtml(item.files),
            receiptsHtml,
        ].filter(Boolean).join('');
        const subHtml = subParts ? `<div class="turn-event-sub">${subParts}</div>` : '';
        const rightMeta = `<span class="turn-event-right">${safetyHtml}${badgeHtml}<small class="turn-event-status">${actions.escapeHtml(item.status)}</small>${item.detail ? '<span class="turn-activity-chevron" aria-hidden="true">›</span>' : '<span class="turn-activity-chevron-spacer" aria-hidden="true"></span>'}</span>`;
        const headRow = `<div class="turn-event-head"><span class="turn-activity-icon" aria-hidden="true">${turnEventIconSvg(item.kind)}</span><strong class="turn-event-title">${actions.escapeHtml(item.title)}</strong>${rightMeta}</div>`;
        if (!item.detail) return `<div class="${classes}"><div class="turn-event-main">${headRow}${subHtml}</div></div>`;
        return `<details class="${classes}" data-activity-key="${actions.escapeHtml(item.key)}"><summary>${headRow}${subHtml}</summary><div class="turn-activity-content"><pre>${actions.escapeHtml(item.detail)}</pre></div></details>`;
    }

    function turnEventRowsHtml(events, { includeRunning = false, active = false } = {}) {
        const items = mergeWorkerLifecycleEvents(events)
            .map((event, index) => {
                const item = turnEventPresentation(event);
                return item ? { ...item, key: activityKey(`event:${event.event_id || event.metadata?.call_id || index}`) } : null;
            })
            .filter((item) => item && (includeRunning || !item.running))
            .reduce(collapseRepeatedEventItems, []);

        const out = [];
        let i = 0;
        while (i < items.length) {
            const cur = items[i];
            if (['inspection', 'commands'].includes(cur.kind) && !cur.failed && !cur.running) {
                let j = i + 1;
                while (j < items.length && items[j].kind === cur.kind && !items[j].failed && !items[j].running) {
                    j += 1;
                }
                if (j - i >= 2) {
                    const cluster = items.slice(i, j);
                    const label = cur.kind === 'inspection' ? 'Inspecting project' : 'Running commands';
                    const clusterKey = activityKey(`cluster:${cur.key}:${cluster.length}`);
                    const body = cluster.map((entry) => renderTurnEventItemHtml(entry, active)).join('');
                    out.push(
                        `<details class="turn-phase-cluster" data-activity-key="${actions.escapeHtml(clusterKey)}"><summary><span class="turn-activity-icon" aria-hidden="true">${turnEventIconSvg(cur.kind)}</span><strong class="turn-phase-title">${label}</strong><span class="turn-event-right"><span class="turn-activity-count">${cluster.length} steps</span><span class="turn-activity-chevron" aria-hidden="true">›</span></span></summary><div class="turn-event-stream turn-tree-rail">${body}</div></details>`
                    );
                    i = j;
                    continue;
                }
            }
            out.push(renderTurnEventItemHtml(cur, active));
            i += 1;
        }
        return out.join('');
    }

    function completedTurnActivityHtml(turn) {
        if (turn && context.currentWorkflowRun && (String(turn.workflow_run_id || turn.run_id || '') === String(actions.workflowRunId?.(context.currentWorkflowRun)))) return '';
        const events = Array.isArray(turn?.events) ? turn.events : [];
        const pendingApprovals = events
            .filter((event) => event?.metadata?.approval_request?.status === 'pending')
            .map((event) => approvalCardHtml(event.metadata.approval_request))
            .join('');
        const remainingEvents = pendingApprovals
            ? events.filter((event) => event?.metadata?.approval_request?.status !== 'pending')
            : events;
        const rows = turnEventRowsHtml(remainingEvents);
        if (!rows && !pendingApprovals) return '';
        const status = String(turn?.status || '').toLowerCase();
        const outcomeStatus = executionStatus(status || 'incomplete');
        const failed = ['failed', 'partial'].includes(outcomeStatus);
        const stepCount = remainingEvents.filter((ev) => String(ev?.event_type || '').toLowerCase().startsWith('tool_')).length;
        const duration = Number(turn?.duration_seconds);
        const elapsedText = Number.isFinite(duration) && duration > 0 ? actions.formatSeconds(duration, true) : '';
        const disclosure = rows
            ? renderUnifiedExecutionRailHtml({
                  key: activityKey(`turn:${turn.turn_id}`),
                  title: executionLabel(outcomeStatus),
                  status: outcomeStatus,
                  elapsedText,
                  eventRowsHtml: rows,
                  eventCount: stepCount,
                  openByDefault: failed,
                  escapeHtml: actions.escapeHtml,
                  formatSeconds: actions.formatSeconds,
                  activityKey,
              })
            : '';
        return `${pendingApprovals}${disclosure}`;
    }

    function executiveSummaryHtml(message) {
        const summary = message?.executive_summary;
        if (!summary || !summary.show_card) return '';
        const proof = String(summary.proof || '').trim();
        const yourCall = String(summary.your_call || '').trim();
        const proofLower = proof.toLowerCase();
        // Anti-bloat: only render the summary callout when user action is needed or verification failed/pending.
        const isAlert = Boolean(yourCall) || /failed|waiting|needed|blocked/.test(proofLower);
        if (!isAlert) return '';
        const proofTone = /failed/.test(proofLower) ? 'is-fail' : 'is-warn';
        const proofBadge = proof ? `<span class="turn-exec-proof ${proofTone}">${actions.escapeHtml(proof)}</span>` : '';
        const callHtml = yourCall ? `<p class="turn-exec-call"><strong>Your call:</strong> ${actions.escapeHtml(yourCall)}</p>` : '';
        return `<div class="turn-exec-summary${yourCall ? ' has-call' : ''}" data-executive-summary>${proofBadge}${callHtml}</div>`;
    }

    function messageHtml(message, index, latestAssistantIndex, turnActivity = null, instruction = '', durableActivityKeys = new Set(), messages = []) {
        const role = message.role || 'assistant';
        if (role === 'user') {
            const presentation = userMessagePresentation(message);
            const media = (message.attachments || []).map(item => {
                const mime = String(item.mime_type || '').toLowerCase();
                const name = String(item.name || 'Attachment');
                const kind = mime.startsWith('audio/') || ['audio', 'voice', 'ptt'].includes(String(item.kind || '').toLowerCase()) ? 'audio' : mime.startsWith('video/') ? 'video' : mime.startsWith('image/') || /\.(png|jpe?g|gif|webp|avif)$/i.test(name) ? 'image'
                    : mime.startsWith('video/') || /\.(mp4|webm|mov|3gp)$/i.test(name) ? 'video'
                    : mime.startsWith('audio/') || ['audio', 'voice', 'ptt'].includes(item.kind) || /\.(oga|ogg|opus|mp3|m4a|wav|aac|flac)$/i.test(name) ? 'audio' : 'file';
                const label = { image: 'Image', video: 'Video', audio: 'Audio', file: 'File' }[kind];
                const error = item.download_error || item.error || '';
                const tip = `${name}${item.transcript ? `\n\nTranscript:\n${item.transcript}` : ''}${error ? `\n${error}` : ''}`;
                const paths = { video: 'M6 3 13 8 6 13z', audio: 'M3 6v4h3l4 3V3L6 6zm10-1v6', file: 'M4 2h5l3 3v9H4zM9 2v4h3' };
                const icon = `<svg viewBox="0 0 16 16" aria-hidden="true"><path d="${paths[kind] || paths.file}"/></svg>`;
                if (error) return `<div class="thread-source-file thread-source-file-failed" role="status" title="${actions.escapeHtml(tip)}">${icon}<span>Unavailable</span></div>`;
                if (!/^\/api\/workflows\/studio\/tasks\/\d+\/attachments\/[a-f0-9]+$/.test(item.url || '')) return '';
                const meta = { ...item, display_name: label,
                    transcription_url: ['audio', 'video'].includes(kind) ? `${item.url}/transcript` : '' };
                const payload = actions.escapeHtml(JSON.stringify(meta));
                const thumb = kind === 'image' ? `<img src="${actions.escapeHtml(item.url)}" alt="" loading="lazy">` : icon;
                return `<button type="button" class="thread-source-file thread-media-${kind}" title="${actions.escapeHtml(tip)}" data-tooltip="${actions.escapeHtml(tip)}" aria-label="Open ${label.toLowerCase()}: ${actions.escapeHtml(name)}" data-thread-file-preview="${payload}">${thumb}<span>${label}</span></button>`;
            }).join('');
            return `<article class="studio-message user"><div class="user-message">${actions.escapeHtml(presentation.content)}${messageSkillIconsHtml({ skills: presentation.skills })}${media ? `<div class="thread-source-files" aria-label="Source attachments">${media}</div>` : ''}${sourceEvidenceHtml(presentation.evidence, message.chat_row_id || index)}</div></article>`;
        }
        if (role === 'tool') {
            const tool = message.tool_event || {};
            if (isDurableActivityDuplicate(tool, durableActivityKeys)) return '';
            if (liveLegacyActivityEvents(context.currentChat).some(event => event.legacyIndex === index)) return '';
            return `<div class="activity-group">${activityHtml(Object.assign({}, tool, { timestamp: message.timestamp }))}</div>`;
        }
        if (role === 'workflow') {
            return workflowMessageHtml(message, index, messages);
        }
        const ticketMove = ticketMovePresentation(message);
        if (ticketMove) return ticketMoveHtml(message, ticketMove);
        if (message.spoken) return spokenMessageHtml(message);
        const latest = index === latestAssistantIndex;
        // Incoming-origin threads: a client message drafted in prose moves to Message Client.
        const clientDraft = context.currentChat?.has_reply_source
            ? splitClientDraft(workflowSafeAssistantContent(message.content || ''))
            : { content: workflowSafeAssistantContent(message.content || ''), draft: '' };
        const statusMarker = splitStatusMarker(clientDraft.content);
        const deMashed = separateStructuredProgress(statusMarker.content, {
            structuredProgress: message.progress_updates || message.metadata?.progress_updates || null,
            isLive: false,
        });
        const progressHtml = renderProgressTimelineHtml(deMashed.progress, {
            escapeHtml: actions.escapeHtml,
            key: activityKey(`progress:${message.chat_row_id || index}`),
            provenance: deMashed.provenance,
        });
        const content = deMashed.body;
        const projectId = Number(context.currentChat?.project_id || context.selectedProjectId || 0);
        const mediaStripHtml = renderMediaArtifactsStripHtml(
            extractResponseMediaArtifacts(content, projectId),
            { escapeHtml: actions.escapeHtml }
        );
        const assistantIdentity = window.DecisionsAssistantIdentity?.html() || '<span class="assistant-avatar-fallback" aria-hidden="true"></span>';
        const canReply = latest && !messages.slice(index + 1).some((item) => item.role === 'user');
        return `<article class="studio-message assistant"${clientDraft.draft ? ` data-client-draft="${actions.escapeHtml(clientDraft.draft)}"` : ''}><div class="message-avatar" data-assistant-identity>${assistantIdentity}</div><div class="message-body">${executiveSummaryHtml(message)}${completedTurnActivityHtml(turnActivity)}${progressHtml}${deMashed.provenance === 'legacy' ? `<details class="response-original"><summary>Original response</summary><pre>${actions.escapeHtml(statusMarker.content)}</pre></details>` : ''}<div class="message-markdown">${assistantMarkdown(content)}</div>${mediaStripHtml}${latest ? turnChangesHtml() : ''}${messageActionsHtml(message, index, latest, canReply, statusMarker.status)}${clientCalloutHtml(message, index, canReply, messages)}</div></article>`;
    }

    // Spoken versions from the Read response button: quiet row, Copy only, never "final".
    const TURN_HARNESS_LABELS = { pi: 'Pi', cursor: 'Cursor', codex: 'Codex', claude_code: 'Claude Code', kilocode: 'Kilo' };
    // Small label under a sent message: which tier + harness/model Auto picked (or the fixed choice).
    function turnRouteLabelHtml(message) {
        // 2026-10-22 uiclean: label no longer rendered under user bubbles (overlapped next row as stray "Fixed: Codex" text).
        const routes = context.turnRoutes || {};
        const entry = message.chat_row_id != null ? routes[String(message.chat_row_id)] : null;
        if (!entry || !entry.backend) return '';
        const harness = entry.provider === 'kilocode' && entry.backend === 'pi' ? 'Kilo' : TURN_HARNESS_LABELS[entry.backend] || entry.backend;
        const model = entry.model && entry.model.toLowerCase() !== 'auto' ? shortModelName(entry.model) : '';
        const tier = entry.complexity ? entry.complexity[0].toUpperCase() + entry.complexity.slice(1) : '';
        const auto = entry.route_mode !== 'manual';
        const text = auto ? `Auto: ${[tier, harness, model].filter(Boolean).join(', ')}` : `Fixed: ${[harness, model].filter(Boolean).join(' · ')}`;
        const full = `${auto ? 'Auto picked' : 'Fixed choice'}: ${tier ? `${tier} complexity, ` : ''}${harness}${entry.model ? ` with ${entry.model}` : ''}${entry.provider ? ` (${entry.provider})` : ''}`;
        const skillIds = Array.isArray(entry.skill_ids) ? entry.skill_ids.filter(Boolean) : [];
        const skillNames = skillIds.map((id) => skillDisplayName(id));
        const skillNote = skillNames.length
            ? ` <span class="turn-skill-note" title="${actions.escapeHtml(`${entry.skills_auto ? 'Auto-matched' : 'Selected'} skills: ${skillNames.join(', ')}`)}">· ${actions.escapeHtml(skillNames.length > 2 ? `${skillNames.slice(0, 2).join(', ')} +${skillNames.length - 2}` : skillNames.join(', '))}</span>`
            : '';
        return `<div class="turn-route-label${auto ? ' auto' : ' fixed'}" title="${actions.escapeHtml(full)}">${actions.escapeHtml(text)}${skillNote}</div>`;
    }

    function spokenMessageHtml(message) {
        const assistantIdentity = window.DecisionsAssistantIdentity?.html() || '<span class="assistant-avatar-fallback" aria-hidden="true"></span>';
        const rowAttr = message.chat_row_id != null ? ` data-chat-row-id="${actions.escapeHtml(String(message.chat_row_id))}"` : '';
        return `<article class="studio-message assistant spoken-message" data-spoken-message${rowAttr}><div class="message-avatar" data-assistant-identity>${assistantIdentity}</div><div class="message-body"><div class="message-markdown">${assistantMarkdown(message.content || '')}</div><footer class="message-footer">${turnTimingHtml(message)}</footer></div></article>`;
    }

    // Append a spoken row in place (no full re-render) so the final reply's buttons stay put.
    function appendSpokenMessage(message, onCopy) {
        const list = el('message-list'); list.__lastRenderedHtml = null; // in-place edit: next full render must not be skipped
        if (!list) return null;
        const holder = document.createElement('div');
        holder.innerHTML = spokenMessageHtml(Object.assign({}, message, { spoken: true }));
        const node = holder.firstElementChild;
        const anchor = list.querySelector('[data-workflow-runner="live"]');
        list.insertBefore(node, anchor && anchor.parentElement === list ? anchor : null);
        return node;
    }

    function workflowSafeAssistantContent(value) {
        const text = String(value || '').trim();
        const low = text.toLowerCase();
        if (
            low.includes('this work runs on openrouter') ||
            low.includes('passed readiness but failed the actual work') ||
            low.includes('model request failed while trying to generate')
        ) {
            return 'The previous workflow attempt stopped before completion. The technical cause is preserved in the ticket Activity and audit history.';
        }
        return text;
    }

    function isDevelopmentConversationNoise(message, currentChat) {
        if (!currentChat?.project_id || String(message?.role || '').toLowerCase() !== 'user') return false;
        const text = String(message?.content || message?.input || '').trim().toLowerCase();
        return /^(?:hello(?:,? are you there)?|are you alive\??(?: hello\.)?|how(?: are| you) doing\??|yo,? what'?s up\??)$/.test(text);
    }

    function turnCommand(event) {
        const metadata = event?.metadata || {};
        const value = metadata.command || metadata.command_preview || metadata.cmd || '';
        if (Array.isArray(value))
            return value
                .map((part) => String(part))
                .join(' ')
                .trim();
        if (value) return String(value).trim();
        const summary = String(event?.summary || '').trim();
        return /^command:\s*/i.test(summary) ? summary.replace(/^command:\s*/i, '').trim() : '';
    }

    function completedTurnActionsHtml(events) {
        const rows = turnEventRowsHtml(events, { active: true });
        return rows ? `<div class="active-turn-history turn-event-stream" aria-label="Completed actions">${rows}</div>` : '';
    }

    function currentTurnAction(latest, fallbackLabel, fallbackDetail) {
        const type = String(latest?.event_type || '').toLowerCase();
        const status = String(latest?.status || '').toLowerCase();
        const toolName = String(latest?.metadata?.tool_name || latest?.tool_name || latest?.title || '').toLowerCase();
        if (type === 'tool_completed' && /^(model_progress|read_file|list_files|search_files|read_attachment)$/.test(toolName)) {
            return ['Working', 'on the response'];
        }
        if (type !== 'tool_started' || !['running', 'queued', 'initializing'].includes(status)) {
            return [fallbackLabel, fallbackDetail];
        }
        if (isRoutineShellStep(latest)) return ['Running', 'commands…'];
        if (/agent|reviewer|subagent/.test(toolName)) {
            const agent = turnEventAgentName(latest);
            if (/cursor/i.test(agent) || /cursor/.test(toolName)) return ['Cursor is working', ''];
            return ['Working with', agent];
        }        if (/pytest|test\b|vitest|jest|playwright test|cypress|lint|ruff/.test(`${toolName} ${turnCommand(latest)}`))
            return ['Running', 'tests', turnCommand(latest)];
        if (/replace_text|write_file|edit|patch/.test(toolName)) return ['Editing', 'files'];
        if (/run_command|terminal|shell|command/.test(toolName)) return ['Running', 'a command', turnCommand(latest)];
        if (/view_image|image|screenshot/.test(toolName)) return ['Viewing', 'an image'];
        if (/search_files|search|rg/.test(toolName)) return ['Searching', 'the project'];
        if (/read_file|list_files|read|list/.test(toolName)) return ['Reading', 'project files'];
        return [fallbackLabel, fallbackDetail];
    }

    function workflowDefinitionFor(event = {}) {
        const workflowId = Number(event.workflow_id || context.currentWorkflow?.id || 0);
        if (workflowId && Number(context.currentWorkflow?.id) === workflowId) return context.currentWorkflow;
        if (workflowId && Array.isArray(context.workflows)) {
            return context.workflows.find((item) => Number(item.id) === workflowId) || null;
        }
        return context.currentWorkflow || null;
    }

    function workflowStepStatuses(steps, run, event = {}) {
        return workflowSteps(steps, run || {}, event);
    }

    function workflowEvents(run, mode) {
        if (mode !== 'live') return uniqueExecutionEvents(run?.events || []);
        return uniqueExecutionEvents([
            ...(context.currentChat?.active_turn?.events || []),
            ...liveLegacyActivityEvents(context.currentChat),
        ]).filter(item => !item.metadata?.approval_request);
    }

    function workflowRunnerHtml({ workflow, run = null, event = {}, mode = 'live' } = {}) {
        const steps = actions.workflowStepList?.(workflow) || (Array.isArray(workflow?.steps) ? workflow.steps : []);
        if (!steps.length && !event.summary && !workflow?.name) return '';
        const namedSteps = steps.length
            ? steps
            : [{ id: event.step_id || 1, name: event.step_name || event.phase || 'Step', position: 0 }];
        const statusSteps = workflowStepStatuses(namedSteps, run, event);
        const count = statusSteps.length;
        const runStatus = String(presentedRunStatus(run || {}, run?.status || event.status || (mode === 'done' ? 'completed' : 'running'))).toLowerCase();
        const gateWait = checkpointGateAwaitingApproval(run || {});
        const workingIndex = statusSteps.findIndex(step => String(step.id) === String(run?.current_step_id || event.step_id)) >= 0
            ? statusSteps.findIndex(step => String(step.id) === String(run?.current_step_id || event.step_id))
            : statusSteps.findIndex(step => ['running', 'waiting', 'failed'].includes(step.status));
        const activeIndex = workingIndex >= 0 ? workingIndex : mode === 'done' ? count - 1 : 0;
        const title = workflow?.name || event.workflow_name || 'Workflow';
        const events = workflowEvents(run, mode);
        const thisRunId = actions.workflowRunId?.(run) || event?.run_id || '';
        const isCurrentWorkflowRun = mode === 'live' || Boolean(thisRunId && String(thisRunId) === String(actions.workflowRunId?.(context.currentWorkflowRun) || ''));
        const workers = Array.isArray(run?.subagents)
            ? run.subagents
            : Array.isArray(run?.workers)
            ? run.workers
            : isCurrentWorkflowRun && Array.isArray(context.currentChat?.development_subagents)
            ? context.currentChat.development_subagents
            : [];
        const outcome = executionOutcome(run || {status: event.status}, statusSteps, workers);
        const eventStep = item => String(item.step_id || item.metadata?.step_id || '');
        const workerStep = item => String(item.step_id || item.workflow_step_id || '');
        const workerHtml = list => renderSwarmDeckHtml(list, {escapeHtml: actions.escapeHtml, formatSeconds: actions.formatSeconds, activityKey});
        const stepActivityHtml = step => {
            const rows = turnEventRowsHtml(events.filter(item => eventStep(item) === String(step.id)), {includeRunning: true, active: mode === 'live'});
            const ownWorkers = workers.filter(item => workerStep(item) === String(step.id));
            return rows || ownWorkers.length ? `<div class="wf-step-evidence">${rows ? `<div class="turn-event-stream">${rows}</div>` : ''}${workerHtml(ownWorkers)}</div>` : '';
        };
        const stepRoutes = run?.step_routes || {};
        const routeDataFor = (step) => {
            if (step.action_type === 'run_command') {
                const route = step.config?.command_model_route;
                return route?.provider && route?.model
                    ? { backend: route.provider, model: route.model, source: 'command', rationale: 'The command calls this model directly.' }
                    : { backend: 'Shell command', rationale: 'The command controls any model it calls.' };
            }
            return stepRoutes[String(step.id)] || stepRoutes[step.id] || {};
        };
        const routeFor = (step) => {
            const route = routeDataFor(step);
            return [route.backend || route.backend_id, route.model || step.model].filter(Boolean).join(' · ');
        };
        const activeStepId = statusSteps[activeIndex]?.id;
        const activityFor = (step) => {
            if (String(step.id) !== String(activeStepId)) return {};
            const recent = Array.isArray(run?.recent_activity) ? run.recent_activity : [];
            const sameStep = (item) => item && item.step_id != null && String(item.step_id) === String(step.id);
            const matched = recent.find(sameStep);
            if (matched) return matched;
            const unscoped = recent.find((item) => item && (item.step_id == null || item.step_id === ''));
            const last = run?.last_activity || {};
            const candidate = unscoped || last;
            if (candidate?.step_id != null && String(candidate.step_id) !== String(step.id)) return {};
            return candidate || {};
        };
        const activityText = (activity) => {
            const type = String(activity?.event_type || '').replaceAll('_', ' ');
            const message = String(activity?.message || '').trim();
            const error = String(activity?.error || '').trim();
            if (message === 'thinking_delta') return 'Thinking through the next change...';
            if (message === 'turn_start' || message === 'turn_end') return 'Working on this step...';
            if (message === 'tool_execution_start') return 'Running step tools...';
            if (message === 'tool_execution_update') return 'Editing files and running checks...';
            if (message === 'tool_execution_end') return 'Finishing step checks...';
            if ((/^Project execution session failed\.?$/i.test(message) || !message) && error) {
                return error;
            }
            if (message) return message;
            if (type) return `${type.charAt(0).toUpperCase()}${type.slice(1)}.`;
            if (gateWait) return 'Awaiting approval';
            return ['running', 'queued'].includes(runStatus) ? 'Working on this step...' : 'Ready.';
        };
        const outputFor = (step) => {
            if (step.result?.output) return String(step.result.output);
            if (Number(step.id) === Number(run?.latest_step_output?.step_id)) return String(run.latest_step_output.text || '');
            if (mode === 'done') return '';
            const own = step.output || step.last_output || step.result || '';
            if (own) return String(own);
            return String(step.id) === String(activeStepId) ? String(event.summary || run?.last_output || run?.summary || '') : '';
        };
        const stepButtonAttrs = (step, index) => {
            const route = routeDataFor(step);
            const activity = activityFor(step);
            const reason = route.rationale || route.reason || activity.selection_reason || '';
            return `${workflowStepDataAttrs(step, index, { escapeHtml: actions.escapeHtml, route: routeFor(step), output: outputFor(step), selected: index === activeIndex }).replace(/role="tab" aria-selected="(?:true|false)" tabindex="-?\d+"/, 'aria-haspopup="dialog"').replace(/data-step-output="[^"]*"/, `data-step-output="${actions.escapeHtml(outputFor(step))}"`)} data-step-position="${index + 1} of ${count}" data-step-backend="${actions.escapeHtml(route.backend || route.backend_id || activity.backend || '')}" data-step-model="${actions.escapeHtml(route.model || step.model || activity.model || '')}" data-step-complexity="${actions.escapeHtml(route.complexity || activity.complexity || '')}" data-step-source="${actions.escapeHtml(route.source || '')}" data-step-reason="${actions.escapeHtml(reason)}" data-step-feedback="${actions.escapeHtml(activityText(activity))}" data-step-feedback-at="${actions.escapeHtml(messageTime(activity.at))}"`;
        };
        const verticalStepGlyph = (st) => {
            if (st === 'done' || st === 'completed' || st === 'succeeded') {
                return '<span class="exec-rail-glyph is-done" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6"></circle><path d="M5.4 8.1l1.7 1.7 3.6-3.7"></path></svg></span>';
            }
            if (st === 'running' || st === 'in_progress' || st === 'active') {
                return '<span class="exec-rail-glyph is-running" aria-hidden="true"><span class="exec-rail-spinner"></span></span>';
            }
            if (st === 'failed' || st === 'error') {
                return '<span class="exec-rail-glyph is-failed" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"><circle cx="8" cy="8" r="6"></circle><path d="M5.8 5.8l4.4 4.4M10.2 5.8l-4.4 4.4"></path></svg></span>';
            }
            if (st === 'waiting' || st === 'paused' || st === 'blocked') {
                return '<span class="exec-rail-glyph is-waiting" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"><circle cx="8" cy="8" r="6"></circle><path d="M6.5 5.8v4.4M9.5 5.8v4.4"></path></svg></span>';
            }
            return '<span class="exec-rail-glyph is-pending" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45"><circle cx="8" cy="8" r="6"></circle></svg></span>';
        };
        const verticalStepsList = `<ol class="wf-vertical-steps" aria-label="${actions.escapeHtml(title)} steps">${statusSteps
            .map((step, index) => {
                const st = String(step.status || 'pending').toLowerCase();
                const isActive = index === activeIndex && ['running', 'waiting', 'failed', 'paused', 'stopped', 'stopping', 'partial'].includes(st);
                const stepActivity = isActive ? activityFor(step) : {};
                const liveDetail = isActive
                    ? activityText(stepActivity)
                    : st === 'failed'
                    ? String(outputFor(step) || step.description || '').trim()
                    : '';
                const stepTime = isActive && stepActivity.at ? messageTime(stepActivity.at) : '';
                const desc = ''; // Full instructions remain available from the step control.
                const subline = liveDetail || desc;
                return `<li class="wf-vstep status-${actions.escapeHtml(st)}${isActive ? ' is-current' : ''}" data-patch-key="step:${actions.escapeHtml(step.id)}" role="presentation">
                    <button type="button" class="wf-vstep-btn" ${stepButtonAttrs(step, index)}>
                        <span class="wf-vstep-row">
                            ${verticalStepGlyph(st)}
                            <span class="wf-vstep-title">${actions.escapeHtml(step.name || `Step ${index + 1}`)}</span>
                            <span class="wf-vstep-state">${actions.escapeHtml(st === 'pending' ? 'Not recorded' : (st === 'waiting' || gateWait && isActive ? 'Awaiting gate' : executionLabel(st)))}${step.attempts > 1 ? ` · attempt ${step.attempts}` : ''}</span>${stepTime && !gateWait ? `<time class="wf-vstep-time" datetime="${actions.escapeHtml(stepActivity.at)}">${actions.escapeHtml(stepTime)}</time>` : ''}
                        </span>
                        ${subline ? `<span class="wf-vstep-detail">${actions.escapeHtml(subline)}</span>` : ''}
                    </button>
                    ${stepActivityHtml(step)}
                </li>`;
            })
            .join('')}</ol>`;
        const runId = String(actions.workflowRunId?.(run) || event.run_id || '');
        const interaction = (context.controlState?.interactions || []).find((item) => String(item.run_id || '') === runId) || null;
        const interactionActions = Array.isArray(interaction?.allowed_actions) ? interaction.allowed_actions : [];
        const actionable = interactionActions.filter((action) => action !== 'feedback');
        const restarting = ['waiting', 'paused'].includes(runStatus)
            && (run?.waiting_kind === 'restart_recovery' || interaction?.kind === 'restart_recovery');
        const needsApproval = gateWait || actionable.includes('approve') || interaction?.kind === 'provider_preflight';
        const runBadge = restarting ? 'Interrupted' : needsApproval ? 'Awaiting approval' : actions.statusLabel(runStatus);
        const checkpointTitle = {
            resolving: 'Applying checkpoint decision',
            unconfirmed: 'Checkpoint decision unconfirmed',
        }[interaction?.decision_status] || (restarting ? 'Review interrupted workflow'
            : interaction?.briefing ? (interaction.kind === 'step_review' ? 'Review this step' : 'Review before starting')
            : needsApproval ? 'Approval required' : 'Workflow checkpoint');
        const approval = run?.pending_route_approval || {};
        const budgetApproval = false; // budget gate removed
        const waitingPrompt = interaction?.review_notice || (budgetApproval
            ? run?.blueprint?.interrupt_line?.question || run?.waiting_prompt || 'The run budget is exhausted. Raise the budget to continue, or stop.'
            : interaction?.kind === 'provider_preflight' && (approval.name || approval.model)
            ? `Use ${approval.name || approval.model} for this step and continue the workflow.`
            : run?.worker_question || run?.waiting_prompt || 'Review the pending checkpoint before the workflow continues.');
        // Say why approval is needed: the step it is for and the recorded reason, not only "Approval required".
        const approvalStep = statusSteps[activeIndex];
        const approvalStepRoute = routeDataFor(approvalStep);
        const approvalReason = needsApproval
            ? String(approval.reason || approval.rationale || interaction?.reason || interaction?.summary
                || approvalStepRoute.rationale || approvalStepRoute.reason || '').trim()
            : '';
        const approvalFor = needsApproval && approvalStep?.name ? `Step ${activeIndex + 1} of ${count}: ${approvalStep.name}` : '';
        const approvalWhyHtml = needsApproval && !interaction?.briefing && (approvalFor || approvalReason)
            ? `<p class="thread-workflow-checkpoint-why" data-approval-why>${approvalFor ? `<span>${actions.escapeHtml(approvalFor)}</span>` : ''}${approvalReason ? `<span>Why: ${actions.escapeHtml(approvalReason)}</span>` : ''}</p>`
            : '';
        const checkpointNotice = interaction?.decision_status === 'unconfirmed'
            ? 'The desktop restarted before it could confirm the decision. Review this run before continuing.'
            : interaction?.decision_status === 'resolving' || interaction?.briefing ? '' : waitingPrompt;
        const briefing = interaction?.briefing
            ? `<div class="message-markdown thread-workflow-briefing">${assistantMarkdown(interaction.briefing.replace(/\n(?=\*\*)/g, '\n\n'))}</div>`
            : '';
        const decision = run?.approval_decision && typeof run.approval_decision === 'object' ? run.approval_decision : null;
        const decisionHtml = decision
            ? `<div class="message-markdown thread-workflow-briefing"><strong>${actions.escapeHtml(decision.title || 'Awaiting approval')}</strong>${decision.about_to_do ? `<p>${actions.escapeHtml(decision.about_to_do)}</p>` : ''}${decision.recommendation ? `<p>${actions.escapeHtml(decision.recommendation)}</p>` : ''}</div>`
            : '';
        const fallbackActions = !actionable.length && gateWait
            ? `<div class="thread-workflow-checkpoint-actions"><button type="button" class="thread-workflow-checkpoint-action primary" data-workflow-gate-continue="${actions.escapeHtml(runId)}">Go</button><button type="button" class="thread-workflow-checkpoint-action" data-workflow-gate-continue="${actions.escapeHtml(runId)}">Approve</button><button type="button" class="thread-workflow-checkpoint-action danger" data-workflow-gate-reject="${actions.escapeHtml(runId)}">Reject</button></div>`
            : '';
        const checkpoint = ['waiting', 'paused'].includes(runStatus) || gateWait
            ? `<section class="thread-workflow-checkpoint" aria-label="${checkpointTitle}">
                <div><strong>${checkpointTitle}</strong>${briefing || decisionHtml}${checkpointNotice ? `<p>${actions.escapeHtml(checkpointNotice)}</p>` : ''}${approvalWhyHtml}</div>
                ${actionable.length ? `<div class="thread-workflow-checkpoint-actions">${actionable.map((action, index) => `<button type="button" class="thread-workflow-checkpoint-action${index === 0 && action !== 'stop' ? ' primary' : ''}${action === 'stop' ? ' danger' : ''}" data-workflow-interaction-token="${actions.escapeHtml(interaction.token)}" data-workflow-interaction-action="${actions.escapeHtml(action)}">${actions.escapeHtml(action === 'approve' ? (budgetApproval ? 'Raise budget and continue' : (interaction.kind === 'run_briefing' ? 'Go' : 'Approve')) : action === 'stop' ? 'Reject' : actions.actionLabel(action, interaction.kind))}</button>`).join('')}</div>` : fallbackActions}
            </section>`
            : '';
        const viewMode = workflowViewModes.get(activityKey(`workflow-mode:${runId}`)) || readThreadWorkflowView();
        const resultSummary = mode === 'done' ? String(run?.summary || run?.result_packet?.summary || event.summary || '').trim() : '';
        const latestOutput = mode === 'done' ? String(run?.latest_step_output?.text || '').trim() : '';
        const outputStep = latestOutput ? statusSteps.find(step => Number(step.id) === Number(run.latest_step_output.step_id)) : null;
        const result = resultSummary || latestOutput
            ? `<details class="execution-result message-body" data-workflow-run-result="${actions.escapeHtml(runId)}"><summary>Recorded run result</summary>${resultSummary ? `<div class="message-markdown">${assistantMarkdown(resultSummary)}</div>` : ''}${latestOutput && latestOutput !== resultSummary ? `<div class="thread-workflow-result-output"><span>${actions.escapeHtml(outputStep?.name || 'Latest step output')}</span><pre>${actions.escapeHtml(latestOutput)}</pre></div>` : ''}</details>`
            : '';
        const ringPrefix = `thread-wf-${context.currentChat?.id || 'x'}-${runId || 'x'}-${mode}`;
        const ring = workflowLoopHtml(statusSteps, {
            compact: true,
            activeStepId: statusSteps[activeIndex]?.id,
            idPrefix: ringPrefix,
            escapeHtml: actions.escapeHtml,
            statusLabel: (status) => ['waiting', 'paused', 'gate', 'awaiting_gate'].includes(String(status || '').toLowerCase()) ? 'Awaiting gate' : actions.statusLabel(status),
            coreLabel: needsApproval || gateWait ? 'Awaiting gate' : runStatus === 'running' ? 'Running' : runBadge,
            coreCaption: count === 1 ? 'step' : 'steps',
            mapRole: 'list',
            ariaLabel: `${title} step loop`,
            emptyHtml: '',
            buttonAttrs: stepButtonAttrs
        });
        const unscopedRows = turnEventRowsHtml(events.filter(item => !eventStep(item) || !statusSteps.some(step => String(step.id) === eventStep(item))), {includeRunning: true, active: mode === 'live'});
        const unscopedWorkers = workers.filter(item => !workerStep(item) || !statusSteps.some(step => String(step.id) === workerStep(item)));
        const recoveryInfo = ['failed', 'partial', 'stopped'].includes(outcome.status)
            ? executionRecoverySummary(run, statusSteps, outcome, context.changeReview?.review_files || [])
            : null;
        const firstReviewPath = context.changeReview?.review_files?.[0]?.path || '';
        const recovery = recoveryInfo
            ? `<section class="execution-recovery" aria-label="Unfinished work" data-recovery-mode="${actions.escapeHtml(recoveryInfo.continuationMode)}"${recoveryInfo.repeatedBlocker ? ' data-repeated-blocker="true"' : ''}><strong>${actions.escapeHtml(recoveryInfo.label)}</strong>${recoveryInfo.changesWithoutVerification ? `<p class="execution-recovery-changes">Changes made (${recoveryInfo.changesMadeCount} ${recoveryInfo.changesMadeCount === 1 ? 'file' : 'files'}), verification incomplete.${firstReviewPath ? ` <button type="button" class="inline-file-chip kind-file" data-open-diff-drawer="${actions.escapeHtml(firstReviewPath)}">Inspect diff</button>` : ''}</p>` : ''}${recoveryInfo.repeatedBlocker ? `<p class="execution-recovery-repeat">Repeated blocker: ${actions.escapeHtml(recoveryInfo.repeatedBlocker.stepName)} failed ${recoveryInfo.repeatedBlocker.attempts} times${recoveryInfo.repeatedBlocker.sameFinding ? ' with the same finding' : ' (latest finding changed)'}.</p>` : (recoveryInfo.failedCriterion ? `<p>Failed step: ${actions.escapeHtml(recoveryInfo.failedCriterion)}.</p>` : '')}${recoveryInfo.lastFinding ? `<p>Last finding: ${actions.escapeHtml(recoveryInfo.lastFinding)}</p>` : ''}${recoveryInfo.unfinished.length ? `<p>Not confirmed: ${actions.escapeHtml(recoveryInfo.unfinished.join('; '))}.</p>` : ''}${recoveryInfo.failedWorkersCount ? `<p>${recoveryInfo.failedWorkersCount} worker result${recoveryInfo.failedWorkersCount === 1 ? '' : 's'} need review.</p>` : ''}${recoveryInfo.stoppedWorkersCount ? `<p>${recoveryInfo.stoppedWorkersCount} worker${recoveryInfo.stoppedWorkersCount === 1 ? ' was' : 's were'} stopped before finishing.</p>` : ''}${recoveryInfo.hasDisagreement ? '<p>Worker findings disagree with the parent summary. Resolve the contradiction before accepting.</p>' : ''}${recoveryInfo.integrationFailed ? '<p>Integrated verification failed after worker changes.</p>' : ''}<p>${actions.escapeHtml(recoveryInfo.continuationNote)}</p></section>` : '';
        const body = `<div class="thread-workflow-runner ${mode}" data-view="${viewMode}" data-status="${actions.escapeHtml(runStatus)}" role="region" aria-label="${actions.escapeHtml(title)} workflow">
            <div class="execution-view-tools">${workflowViewSwitchHtml(viewMode, { attr: 'data-thread-workflow-view', className: 'workflow-view-switch thread-workflow-view-switch' })}</div>
            ${checkpoint}${recovery}
            <div class="thread-workflow-ring">${ring}</div>
            <div class="thread-workflow-steps">${verticalStepsList}</div>
            ${unscopedRows ? `<details class="execution-other-activity" data-activity-key="${actions.escapeHtml(activityKey(`workflow-events:${runId}`))}"><summary>Run activity <span class="turn-activity-count">${events.filter(item => !eventStep(item)).length} actions</span></summary><div class="turn-event-stream">${unscopedRows}</div></details>` : ''}
            ${workerHtml(unscopedWorkers)}${result}
        </div>`;
        const end = run?.completed_at ? serverDate(run.completed_at).getTime() : gateWait ? NaN : ['running','waiting','stopping'].includes(outcome.status) ? Date.now() : NaN;
        const seconds = run?.started_at ? Math.max(0, Math.round((end - serverDate(run.started_at).getTime()) / 1000)) : 0;
        const heading = outcome.status === 'running' ? (run?.current_step_name || statusSteps[activeIndex]?.name || title) : outcome.label;
        const rail = renderUnifiedExecutionRailHtml({
            key: activityKey(`workflow:${runId || event.workflow_id || 'unknown'}`), title: heading,
            status: outcome.status, steps: statusSteps, bodyHtml: body,
            elapsedText: Number.isFinite(seconds) && seconds > 0 ? actions.formatSeconds?.(seconds, true) || `${seconds}s` : '',
            escapeHtml: actions.escapeHtml, activityKey,
        });
        return `<article class="studio-message workflow-runner" data-workflow-runner="${mode}" data-run-id="${actions.escapeHtml(runId)}" data-patch-key="workflow:${actions.escapeHtml(runId)}">${rail}</article>`;
    }

    function readThreadWorkflowView() {
        try { return localStorage.getItem('decisions.thread.workflow-view') === 'loop' ? 'loop' : 'list'; }
        catch (_) { return 'list'; }
    }

    function openWorkflowStepDialog(button) {
        const dialog = el('thread-workflow-step-dialog');
        if (!dialog) return;
        if (dialog.dataset.backdropBound !== '1') {
            dialog.dataset.backdropBound = '1';
            dialog.addEventListener('click', (event) => {
                if (event.target === dialog) dialog.close('cancel');
            });
        }
        el('thread-workflow-step-position').textContent = `Step ${button.dataset.stepPosition || ''}`.trim();
        el('thread-workflow-step-title').textContent = button.dataset.stepName || 'Workflow step';
        const meta = [
            button.dataset.stepStatus ? actions.statusLabel(button.dataset.stepStatus) : '',
            button.dataset.stepBackend,
            button.dataset.stepModel,
            button.dataset.stepComplexity ? `${button.dataset.stepComplexity} complexity` : '',
            button.dataset.stepSource ? button.dataset.stepSource.replaceAll('_', ' ') : ''
        ].filter(Boolean);
        el('thread-workflow-step-meta').innerHTML = meta.map((item) => `<span>${actions.escapeHtml(item)}</span>`).join('');
        el('thread-workflow-step-reason').textContent = button.dataset.stepReason || 'No model selection reason was recorded for this step.';
        el('thread-workflow-step-instructions').textContent = button.dataset.stepDetail || 'No step instructions are available.';
        const feedback = [button.dataset.stepFeedback, button.dataset.stepOutput].filter(Boolean).join('\n\n');
        el('thread-workflow-step-feedback').textContent = feedback || 'No feedback has been recorded for this step yet.';
        dialog.showModal();
        dialog.querySelector('form')?.scrollTo(0, 0);
    }

    function bindWorkflowStepRails(root) {
        root.querySelectorAll('[data-workflow-runner]').forEach((runner) => {
            runner.querySelectorAll('[data-thread-workflow-view]').forEach((toggle) => {
                if (toggle.dataset.bound) return;
                toggle.dataset.bound = '1';
                toggle.addEventListener('click', () => {
                    const next = toggle.dataset.threadWorkflowView === 'list' ? 'list' : 'loop';
                    workflowViewModes.set(activityKey(`workflow-mode:${runner.dataset.runId}`), next);
                    try { localStorage.setItem('decisions.thread.workflow-view', next); } catch (_) {}
                    runner.querySelector('.thread-workflow-runner')?.setAttribute('data-view', next);
                    runner.querySelectorAll('[data-thread-workflow-view]').forEach((item) => item.setAttribute('aria-pressed', String(item.dataset.threadWorkflowView === next)));
                });
            });
            runner.querySelectorAll('[data-workflow-interaction-action]').forEach((button) => {
                if (button.dataset.bound) return;
                button.dataset.bound = '1';
                button.addEventListener('click', async () => {
                    const label = button.textContent;
                    button.disabled = true;
                    button.textContent = button.dataset.workflowInteractionAction === 'stop' ? 'Stopping...' : 'Approving...';
                    await actions.resolveInteraction(button.dataset.workflowInteractionToken, button.dataset.workflowInteractionAction);
                    if (button.isConnected) {
                        button.disabled = false;
                        button.textContent = label;
                    }
                });
            });
            runner.querySelectorAll('[data-workflow-gate-continue], [data-workflow-gate-reject]').forEach((button) => {
                if (button.dataset.bound) return;
                button.dataset.bound = '1';
                button.addEventListener('click', async () => {
                    const runId = button.dataset.workflowGateContinue || button.dataset.workflowGateReject;
                    const workflowId = context.currentWorkflow?.id || context.currentWorkflowRun?.workflow_id;
                    if (!runId || !workflowId) return;
                    const reject = Boolean(button.dataset.workflowGateReject);
                    button.disabled = true;
                    try {
                        if (reject) {
                            await actions.api(`/workflows/${workflowId}/cancel-run/${runId}`, { method: 'POST', body: {} });
                        } else {
                            await actions.api(`/workflows/${workflowId}/runs/${runId}/continue`, { method: 'POST', body: { input: 'approve' } });
                        }
                        if (typeof actions.refreshShell === 'function') await actions.refreshShell({ preserveConversation: false });
                    } catch (error) {
                        actions.toast?.(error.message || 'Could not resolve the checkpoint.', 'error');
                        if (button.isConnected) button.disabled = false;
                    }
                });
            });

            runner.querySelectorAll('[data-wf-step]').forEach((button) => {
                if (button.dataset.dialogBound) return;
                button.dataset.dialogBound = '1';
                button.addEventListener('click', () => openWorkflowStepDialog(button));
            });
        });
    }

    function liveWorkflowRunnerHtml() {
        const run = context.currentWorkflowRun;
        const workflow = context.currentWorkflow;
        if (!workflow || !actions.isActiveAgentRun?.(run)) return '';
        return workflowRunnerHtml({ workflow, run, mode: 'live' });
    }

    function workflowMessageHtml(message, index = 0, messages = [], inHistory = false) {
        const event = message.workflow_event || {};
        const eventRunId = Number(event.run_id || 0);
        const currentWorkflowRun = context.currentWorkflowRun;
        const matchesCurrent = eventRunId && actions.workflowRunId?.(currentWorkflowRun) === eventRunId;
        if (matchesCurrent && context.currentWorkflow && actions.isActiveAgentRun?.(currentWorkflowRun)) {
            return '';
        }
        if (eventRunId) {
            let lastIndex = -1;
            let terminalIndex = -1;
            messages.forEach((item, itemIndex) => {
                if (item.role !== 'workflow' || Number(item.workflow_event?.run_id || 0) !== eventRunId) return;
                lastIndex = itemIndex;
                if (['completed', 'failed', 'blocked', 'cancelled', 'canceled'].includes(item.workflow_event?.status)) terminalIndex = itemIndex;
            });
            const displayIndex = matchesCurrent || terminalIndex < 0 ? lastIndex : terminalIndex;
            if (displayIndex >= 0 && displayIndex !== index) return '';
        }
        const workflow = workflowDefinitionFor(event);
        const matchingRun = matchesCurrent
            ? currentWorkflowRun
            : { status: event.status, current_step_id: event.step_id, step_id: event.step_id };
        const done = !['initializing', 'queued', 'running', 'waiting', 'paused'].includes(String(matchingRun.status || event.status || '').toLowerCase());
        const runner = workflowRunnerHtml({
            workflow: workflow || { name: event.workflow_name || 'Workflow', steps: [] },
            run: matchingRun,
            event,
            mode: done ? 'done' : 'live'
        });
        const status = String(matchingRun.status || event.status || '');
        const label = inHistory ? `Run #${eventRunId} · ${status === 'failed' ? 'Failed' : actions.statusLabel(status)}` : 'View workflow';
        const hasLaterMessage = messages.slice(index + 1).some(item => item.role === 'user'
            || ((item.role || 'assistant') === 'assistant' && !item.spoken && !ticketMovePresentation(item)));
        return runner;
    }

    function completedWorkflowHistoryHtml(chat, messages) {
        const run = context.currentWorkflowRun;
        const workflow = context.currentWorkflow;
        const runId = Number(actions.workflowRunId?.(run) || 0);
        if (!runId || !workflow || Number(run.chat_id) !== Number(chat.id)
            || !['completed', 'failed', 'blocked', 'cancelled', 'canceled', 'completed_noop'].includes(String(run.status || '').toLowerCase())) return '';
        if (messages.some((message) => message.role === 'workflow' && Number(message.workflow_event?.run_id) === runId)) return '';
        // Some chats expose workflow events only in root metadata, not as
        // transcript messages. Keep the completed own run inspectable anyway.
        const runner = workflowRunnerHtml({ workflow, run, mode: 'done' });
        const hasReply = messages.some(item => (item.role || 'assistant') === 'assistant' && !item.spoken && !ticketMovePresentation(item));
        return runner;
    }

    function liveLegacyActivityEvents(chat) {
        if (!['initializing', 'queued', 'running'].includes(String(context.currentRun?.status || '').toLowerCase())) return [];
        const messages = chat?.messages || [];
        let lastUser = -1;
        messages.forEach((message, index) => { if (message.role === 'user') lastUser = index; });
        return messages.flatMap((message, index) => {
            if (index <= lastUser || message.role !== 'tool') return [];
            const tool = message.tool_event || {};
            const status = String(tool.status || '').toLowerCase();
            return [{...tool, legacyIndex: index, event_id: `legacy:${index}`,
                event_type: status === 'failed' ? 'tool_failed' : status === 'running' ? 'tool_started' : 'tool_completed',
                detail: tool.detail || tool.result_detail || '', metadata: {...tool.metadata, tool_name: tool.tool_name || tool.title || 'tool'}}];
        });
    }


    let streamText = '';
    let streamPaintTimer = 0;

    function streamNearBottom() {
        const conversation = el('conversation');
        if (!conversation) return true;
        return conversation.scrollHeight - conversation.scrollTop - conversation.clientHeight <= 48;
    }

    function paintStreamDraft() {
        streamPaintTimer = 0;
        const list = el('message-list');
        if (!list || !streamText) return;
        const nearBottom = streamNearBottom();
        let article = list.querySelector('.active-turn');
        if (!article) {
            const assistantIdentity = window.DecisionsAssistantIdentity?.html() || '<span class="assistant-avatar-fallback" aria-hidden="true"></span>';
            list.insertAdjacentHTML('beforeend', `<article class="studio-message active-turn" data-patch-key="active-turn"><div class="message-avatar" data-assistant-identity>${assistantIdentity}</div><div class="message-body"><div class="active-turn-draft message-markdown" data-thread-stream></div></div></article>`);
            article = list.querySelector('.active-turn');
        }
        let draft = article.querySelector('.active-turn-draft');
        if (!draft) {
            const body = article.querySelector('.message-body') || article;
            body.insertAdjacentHTML('afterbegin', '<div class="active-turn-draft message-markdown" data-thread-stream></div>');
            draft = article.querySelector('.active-turn-draft');
        }
        const deMashed = separateStructuredProgress(streamText, { isLive: true });
        draft.innerHTML =
            renderProgressTimelineHtml(deMashed.progress, {
                escapeHtml: actions.escapeHtml,
                key: activityKey('progress:live-stream'),
                provenance: deMashed.provenance,
            }) + assistantMarkdown(deMashed.body);
        if (nearBottom) {
            const conversation = el('conversation');
            if (conversation) conversation.scrollTop = conversation.scrollHeight;
        } else {
            el('thread-scroll-bottom-dot')?.classList.remove('hidden');
            updateScrollBottomButton();
        }
    }

    function appendStreamToken(token) {
        const next = String(token || '');
        if (!next) return;
        if (!streamText || next.startsWith(streamText)) streamText = next;
        else if (streamText.endsWith(next) || streamText.includes(next)) return;
        else streamText += next;
        if (!streamPaintTimer) streamPaintTimer = window.setTimeout(paintStreamDraft, 40);
    }

    function hasPersistedReplyForLatestUser(chat) {
        const msgs = Array.isArray(chat?.messages) ? chat.messages : [];
        let lastUserIdx = -1;
        let lastAssistantIdx = -1;
        msgs.forEach((m, idx) => {
            const role = String(m?.role || 'assistant').toLowerCase();
            if (role === 'user') lastUserIdx = idx;
            else if (role === 'assistant' && !m?.spoken && !ticketMovePresentation(m) && String(m?.content || '').trim()) {
                lastAssistantIdx = idx;
            }
        });
        return lastUserIdx < 0 || lastAssistantIdx > lastUserIdx;
    }

    function syncStreamFromRun(chat) {
        const run = context.currentRun || {};
        const active = ['initializing', 'queued', 'running'].includes(String(run.status || '').toLowerCase());
        const official = String(run.streamed_output || '');
        if (!active) {
            // Do not wipe the live streamed response on terminal execution_delta
            // until the persisted assistant message has arrived in chat.messages.
            if (streamText && !hasPersistedReplyForLatestUser(chat || context.currentChat)) {
                return;
            }
            streamText = '';
            if (streamPaintTimer) {
                window.clearTimeout(streamPaintTimer);
                streamPaintTimer = 0;
            }
            return;
        }
        if (official.length > streamText.length && (!streamText || official.startsWith(streamText))) {
            streamText = official;
        }
    }

    function threadStepsList(chat) {
        const raw = Array.isArray(chat?.development_steps)
            ? chat.development_steps
            : Array.isArray(chat?.development?.steps)
            ? chat.development.steps
            : [];
        return raw.filter((item) => item && typeof item === 'object' && String(item.title || '').trim());
    }

    function stepStatusIconHtml(status) {
        const st = String(status || 'pending').toLowerCase();
        if (st === 'done') {
            return '<span class="ag-step-icon is-done" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6"></circle><path d="M5.4 8.2l1.75 1.75L10.8 6.3"></path></svg></span>';
        }
        if (st === 'in_progress') {
            return '<span class="ag-step-icon is-active" aria-hidden="true"><svg viewBox="0 0 16 16"><circle class="ag-dot d1" cx="5.4" cy="5.4" r="1.45"></circle><circle class="ag-dot d2" cx="10.6" cy="5.4" r="1.45"></circle><circle class="ag-dot d3" cx="10.6" cy="10.6" r="1.45"></circle><circle class="ag-dot d4" cx="5.4" cy="10.6" r="1.45"></circle></svg></span>';
        }
        if (st === 'failed') {
            return '<span class="ag-step-icon is-failed" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round"><circle cx="8" cy="8" r="6"></circle><path d="M5.8 5.8l4.4 4.4M10.2 5.8l-4.4 4.4"></path></svg></span>';
        }
        if (st === 'skipped') {
            return '<span class="ag-step-icon is-skipped" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45" stroke-linecap="round"><circle cx="8" cy="8" r="6"></circle><path d="M5.5 8h5"></path></svg></span>';
        }
        return '<span class="ag-step-icon is-pending" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45"><circle cx="8" cy="8" r="6"></circle></svg></span>';
    }

    function threadStepsCardHtml(chat) {
        const steps = threadStepsList(chat);
        if (!steps.length) return '';
        const rows = steps
            .map((step) => {
                const st = String(step.status || 'pending').toLowerCase();
                const statusLabel =
                    st === 'done'
                        ? 'Completed'
                        : st === 'in_progress'
                        ? 'In progress'
                        : st === 'failed'
                        ? 'Failed'
                        : st === 'skipped'
                        ? 'Skipped'
                        : 'Pending';
                return `<li class="ag-step-row status-${actions.escapeHtml(st)}" data-step-status="${actions.escapeHtml(st)}">
                    ${stepStatusIconHtml(st)}
                    <span class="ag-step-title">${actions.escapeHtml(step.title)}</span>
                    <span class="sr-only">${statusLabel}</span>
                </li>`;
            })
            .join('');
        return `<section class="ag-steps-card" data-thread-steps-card aria-label="Task progress checklist"><ol class="ag-steps-list">${rows}</ol></section>`;
    }

    function syncThreadSteps(steps) {
        if (!context.currentChat || !Array.isArray(steps)) return;
        context.currentChat.development_steps = steps;
        if (context.currentChat.development && typeof context.currentChat.development === 'object') context.currentChat.development.steps = steps;
        renderConversation(context.currentChat, {preserveReadingPosition: true});
    }

    function durableTurnActivity(chat) {
        const active = chat.active_turn;
        const run = context.currentRun || {};
        const runStatus = String(run.status || '').toLowerCase();
        const proactiveSummary = run.origin === 'proactive_orchestrator' ? String(run.summary || '').trim() : '';
        const presentedStatus = presentedRunStatus(run, runStatus);
        const runActive = ['running', 'waiting', 'stopping'].includes(executionStatus(presentedStatus));
        const activeEvents = uniqueExecutionEvents([...(Array.isArray(active?.events) ? active.events : []), ...liveLegacyActivityEvents(chat)]);
        const assistantIdentity = window.DecisionsAssistantIdentity?.html() || '<span class="assistant-avatar-fallback" aria-hidden="true"></span>';
        const pendingApprovals = activeEvents.filter(event => event?.metadata?.approval_request?.status === 'pending');
        const gateWait = checkpointGateAwaitingApproval(run);
        if (!runActive) {
            if (streamText && !hasPersistedReplyForLatestUser(chat)) {
                return `<article class="studio-message active-turn" data-patch-key="active-turn"><div class="message-avatar" data-assistant-identity>${assistantIdentity}</div><div class="message-body"><div class="active-turn-draft message-markdown" data-thread-stream>${assistantMarkdown(streamText)}</div></div></article>`;
            }
            return runStatus === 'blocked' && proactiveSummary
                ? `<article class="studio-message active-turn" data-patch-key="active-turn"><div class="message-avatar" data-assistant-identity>${assistantIdentity}</div><div class="message-body" role="status">${actions.escapeHtml(proactiveSummary)}</div></article>`
                : '';
        }
        const reportedPaths = [
            ...gitStatusEntries(run.git_status_after || run.git_status_current),
            ...gitStatusEntries((run.latest_backend_handoff || {}).git_status_after)
        ];
        const paths = Array.from(
            new Set(
                reportedPaths
                    .map((entry) =>
                        String(entry || '')
                            .replace(/^\s*[MADRCU?!]{1,2}\s+/, '')
                            .trim()
                    )
                    .filter(Boolean)
            )
        );
        const latest =
            activeEvents
                .slice()
                .reverse()
                .find((event) => !/^(?:request received|qa message)$/i.test(String(event.title || event.event_type || ''))) || null;
        const activityStatus = String(run.activity_status || '').toLowerCase();
        const signal = `${run.activity || ''} ${latest?.title || ''} ${latest?.event_type || ''} ${latest?.summary || ''}`.toLowerCase();
        const label =
            activityStatus === 'thinking'
                ? 'Thinking'
                : activityStatus === 'updating'
                  ? 'Updating'
                  : activityStatus === 'working'
                    ? 'Working'
                    : ['initializing', 'queued'].includes(runStatus)
                      ? 'Thinking'
                      : paths.length || /updat|writ|edit|patch|file|implement|code/.test(signal)
                        ? 'Updating'
                        : /think|analy|reason|plan|review|inspect|research/.test(signal)
                          ? 'Thinking'
                          : 'Working';
        const detail = label === 'Updating' ? 'files' : label === 'Thinking' ? 'through the request' : 'on the task';
        const [currentLabel, currentDetail, currentCommand] = proactiveSummary
            ? [proactiveSummary, '']
            : currentTurnAction(latest, label, detail);
        const draft = String(streamText || run.streamed_output || '').trim();
        const deMashedDraft = separateStructuredProgress(draft, { isLive: true });
        const progressEntries = Array.isArray(deMashedDraft.progress) ? deMashedDraft.progress : [];
        const stop = proactiveSummary && run.can_stop
            ? '<button type="button" class="header-button danger proactive-turn-stop" data-stop-proactive-turn>Stop</button>'
            : '';
        const steps = threadStepsList(chat);
        const subagents = Array.isArray(chat?.development_subagents) ? chat.development_subagents : [];
        const startedAt = active?.started_at || run.started_at;
        const elapsedText = startedAt && actions.formatSeconds
            ? actions.formatSeconds(Math.max(1, Math.round((Date.now() - serverDate(startedAt).getTime()) / 1000)), true)
            : '';
        const eventRows = turnEventRowsHtml(
            activeEvents.filter((event) => !event?.metadata?.approval_request),
            { includeRunning: true, active: true }
        );
        const railHtml = liveWorkflowRunnerHtml() ? '' : renderUnifiedExecutionRailHtml({
            key: activityKey(`turn:${active?.turn_id || run.turn_id || 'live'}`),
            title: executionStatus(presentedStatus) === 'running' ? currentLabel : executionLabel(presentedStatus),
            subtitle: executionStatus(presentedStatus) === 'running' ? currentDetail : '',
            status: executionStatus(presentedStatus),
            steps,
            elapsedText: gateWait ? '' : elapsedText,
            eventRowsHtml: eventRows,
            eventCount: activeEvents.length,
            subagents,
            currentCommand,
            openByDefault: false,
            escapeHtml: actions.escapeHtml,
            formatSeconds: actions.formatSeconds,
            activityKey,
        });
        const approvalCards = pendingApprovals.map(event => approvalCardHtml(event.metadata.approval_request)).join('');
        const gateCard = gateWait && !liveWorkflowRunnerHtml() ? gateApprovalFallbackHtml(run) : '';
        const runnerLive = Boolean(liveWorkflowRunnerHtml());
        const hasDraft = Boolean(draft || progressEntries.length);
        const hasEvents = Boolean(eventRows || activeEvents.filter((event) => !event?.metadata?.approval_request).length);
        const hasContent = Boolean(
            hasDraft || currentCommand || hasEvents || subagents.length
            || approvalCards || gateCard || stop || (!runnerLive && railHtml)
        );
        // Workflow Studio hides the execution rail while the step runner is live.
        // An active run with no draft, progress, command, events, subagents, or
        // approval card must not leave a bare avatar under the step card.
        if (!hasContent) return '';
        return `<article class="studio-message active-turn" data-patch-key="active-turn"><div class="message-avatar" data-assistant-identity>${assistantIdentity}</div><div class="message-body">
            ${draft ? `<div class="active-turn-draft message-markdown" data-thread-stream>${renderProgressTimelineHtml(deMashedDraft.progress, { escapeHtml: actions.escapeHtml, key: activityKey('progress:live-stream') })}${assistantMarkdown(deMashedDraft.body)}</div>` : ''}
            ${approvalCards}
            ${gateCard}
            ${railHtml}
            ${stop}
        </div></article>`;
    }

    function gateApprovalFallbackHtml(run) {
        const decision = run?.approval_decision && typeof run.approval_decision === 'object' ? run.approval_decision : {};
        const title = decision.title || 'Awaiting approval';
        const summary = decision.recommendation || decision.about_to_do || run?.waiting_prompt || 'This workflow is waiting for your approval.';
        const runId = actions.workflowRunId?.(run) || run?.id || '';
        return `<div class="turn-activity-block dev-approval-card status-pending" data-workflow-gate-card role="group" aria-label="Approval request">
            <div class="dev-approval-head"><strong>${actions.escapeHtml(title)}</strong><span class="dev-approval-status">Awaiting approval</span></div>
            <p class="dev-approval-summary">${actions.escapeHtml(summary)}</p>
            <div class="dev-approval-actions"><button type="button" class="dev-approval-approve" data-workflow-gate-continue="${actions.escapeHtml(String(runId))}">Go</button><button type="button" class="dev-approval-approve" data-workflow-gate-continue="${actions.escapeHtml(String(runId))}">Approve</button><button type="button" class="dev-approval-deny" data-workflow-gate-reject="${actions.escapeHtml(String(runId))}">Reject</button></div>
        </div>`;
    }

    function syncDurableTurnActivity() {
        if (context.currentChat) renderConversation(context.currentChat, {preserveReadingPosition: true});
    }

    function syncLiveWorkflowRunner() {
        if (context.currentChat) renderConversation(context.currentChat, {preserveReadingPosition: true});
    }

    function renderTelegramUpdateStatus(status) {
        const delivery = el('thread-telegram-status');
        if (delivery) {
            const message = typeof status?.message === 'string' ? status.message : '';
            if (delivery.textContent !== message) delivery.textContent = message;
            delivery.dataset.state = status?.state || '';
            delivery.classList.toggle('hidden', !message);
        }
    }

    function renderQueueHandoffStatus(chatId) {
        const queueNotice = el('thread-queue-handoff');
        if (queueNotice) {
            const run = context.currentRun;
            const ownRun = Number(run?.chat_id) === Number(chatId) ? run : null;
            const hold = ownRun?.status === 'completed' ? ownRun.queue_handoff_hold : null;
            const stop = ownRun?.status === 'failed' ? ownRun.queue_scope_stop || ownRun.queue_ide_failure : '';
            const text = hold ? `Queued ticket #${hold.ticket_id} is on hold. ${hold.reason}` : stop || '';
            if (queueNotice.textContent !== text) queueNotice.textContent = text;
            queueNotice.classList.toggle('hidden', !text);
        }
    }

    function listPreviouslyRendered(chat) {
        const list = el('message-list');
        const previous = list?.dataset.renderedChatId;
        if (list) list.dataset.renderedChatId = String(chat.id);
        return previous === String(chat.id);
    }

    function renderConversation(chat, { preserveReadingPosition = false } = {}) {
        syncStreamFromRun();
        const conversation = el('conversation');
        const readingPosition = (preserveReadingPosition || listPreviouslyRendered(chat)) &&
            conversation.scrollHeight - conversation.scrollTop - conversation.clientHeight > 24
            ? conversation.scrollTop : null;
        renderTelegramUpdateStatus(chat.telegram_proposal_update_status);
        renderQueueHandoffStatus(chat.id);
        const warning = el('thread-attachment-warning');
        if (warning) {
            const files = Array.isArray(chat.unavailable_attachment_names) ? chat.unavailable_attachment_names : [];
            const message = files.length ? `Files unavailable: ${files.join(', ')}` : '';
            if (warning.textContent !== message) warning.textContent = message;
            warning.classList.toggle('hidden', !message);
        }
        el('studio-empty').classList.add('hidden');
        const list = el('message-list');
        const workflowNavigation = el('thread-workflow-navigation');
        const focusedKey = captureActivityState(list);
        const messages = chronologicalNotices((chat.messages || [])
            .filter((message) => !isDevelopmentConversationNoise(message, chat)))
            .slice(-140);
        spokenBySource = new Map();
        let previousReplyRowId = null;
        messages.forEach((message) => {
            if ((message.role || 'assistant') !== 'assistant') return;
            if (!message.spoken) {
                if (message.chat_row_id != null) previousReplyRowId = message.chat_row_id;
                return;
            }
            // Older servers omit spoken_source_row_id: link to the reply just above.
            const source = message.spoken_source_row_id ?? previousReplyRowId;
            if (source != null && !spokenBySource.has(String(source))) spokenBySource.set(String(source), message.content || '');
        });
        let latestAssistantIndex = -1;
        messages.forEach((message, index) => {
            if ((message.role || 'assistant') === 'assistant' && !message.spoken && !ticketMovePresentation(message)) latestAssistantIndex = index;
        });
        const turnsByRow = new Map((chat.turns || []).map((turn) => [String(turn.turn_id), turn]));
        const durableActivityKeys = durableActivityDedupeKeys(chat.turns || []);
        const instructionsByRow = new Map(
            messages
                .filter((message) => message.role === 'user' && message.chat_row_id != null)
                .map((message) => [String(message.chat_row_id), userMessagePresentation(message).content])
        );
        const completedWorkflowHistory = completedWorkflowHistoryHtml(chat, messages);
        const currentRunId = actions.workflowRunId?.(context.currentWorkflowRun);
        const previousAttempts = new Map();
        if (currentRunId && context.currentWorkflow) {
            messages.forEach((message, index) => {
                const event = message.workflow_event;
                if (message.role !== 'workflow' || Number(event?.workflow_id) !== Number(context.currentWorkflow.id)
                    || !Number(event.run_id) || Number(event.run_id) === currentRunId) return;
                previousAttempts.set(index, workflowMessageHtml(message, index, messages, true));
            });
        }
        const attempts = Array.from(previousAttempts.values()).filter(Boolean);
        const previousRuns = attempts.length
            ? `<details class="turn-activity-disclosure" data-activity-key="${actions.escapeHtml(activityKey(`workflow-history:${context.currentWorkflow.id}`))}"><summary>Earlier workflow runs (${attempts.length})<span class="turn-activity-chevron" aria-hidden="true">›</span></summary>${attempts.join('')}</details>`
            : '';
        const historyIndex = previousAttempts.keys().next().value;
        const activeHtml = durableTurnActivity(chat);
        const idleStepsHtml = !activeHtml && !context.currentWorkflowRun && threadStepsList(chat).length
            ? `<article class="studio-message thread-steps-article">${threadStepsCardHtml(chat)}</article>`
            : '';
        let lastDayKey = '';
        const nextHtml = `${messages
            .map((message, index) => {
                if (previousAttempts.has(index)) return index === historyIndex ? previousRuns : '';
                const rowId = message.chat_row_id == null ? '' : String(message.chat_row_id);
                const rendered = messageHtml(message, index, latestAssistantIndex, turnsByRow.get(rowId), instructionsByRow.get(rowId) || '', durableActivityKeys, messages);
                let dayBadge = '';
                if (rendered && window.DecisionsDateTime?.localDayKey) {
                    const ts = message.turn_started_at || message.timestamp;
                    const dayKey = window.DecisionsDateTime.localDayKey(ts);
                    if (dayKey && dayKey !== lastDayKey) {
                        lastDayKey = dayKey;
                        dayBadge = window.DecisionsDateTime.dayDividerHtml(ts);
                    }
                }
                return `${index === latestAssistantIndex ? completedWorkflowHistory : ''}${index === latestAssistantIndex ? idleStepsHtml : ''}${dayBadge}${rendered}`;
            })
            .join('')}${latestAssistantIndex < 0 ? `${completedWorkflowHistory}${idleStepsHtml}` : ''}${ticketGoApprovalHtml(chat)}${liveWorkflowRunnerHtml()}${activeHtml}`;
        // 2026-10-22: background polls re-render the same transcript; skip identical rebuilds so the
        // assistant avatar <video>/<img> elements are not re-created (they visibly reset each poll).
        if (list.__lastRenderedHtml === nextHtml && list.childElementCount && !list.classList.contains('hidden')) return;
        list.__lastRenderedHtml = nextHtml;
        patchChildren(list, nextHtml);
        restoreActivityState(list, focusedKey);
        list.classList.remove('hidden');
        actions.bindConversationActions(list, messages);
        bindWorkflowStepRails(list);
        list.querySelectorAll('[data-workflow-gate-continue], [data-workflow-gate-reject]').forEach((button) => {
            if (button.dataset.bound) return;
            button.dataset.bound = '1';
            button.addEventListener('click', async () => {
                const runId = button.dataset.workflowGateContinue || button.dataset.workflowGateReject;
                const workflowId = context.currentWorkflow?.id || context.currentWorkflowRun?.workflow_id;
                if (!runId || !workflowId) return;
                const reject = Boolean(button.dataset.workflowGateReject);
                button.disabled = true;
                try {
                    if (reject) {
                        await actions.api(`/workflows/${workflowId}/cancel-run/${runId}`, { method: 'POST', body: {} });
                    } else {
                        await actions.api(`/workflows/${workflowId}/runs/${runId}/continue`, { method: 'POST', body: { input: 'approve' } });
                    }
                    if (typeof actions.refreshShell === 'function') await actions.refreshShell({ preserveConversation: false });
                } catch (error) {
                    actions.toast?.(error.message || 'Could not resolve the checkpoint.', 'error');
                    if (button.isConnected) button.disabled = false;
                }
            });
        });
        window.requestAnimationFrame(updateScrollBottomButton);
        const workflowRunId = actions.workflowRunId?.(context.currentWorkflowRun);
        const focusedRunner = () => workflowRunId && list.querySelector(
            `[data-workflow-runner="live"][data-run-id="${workflowRunId}"], details[open] [data-workflow-runner="done"][data-run-id="${workflowRunId}"]`
        );
        const runner = focusedRunner();
        const runId = runner?.dataset.runId || '';
        if (readingPosition !== null) {
            conversation.scrollTop = readingPosition;

        } else if (readingPosition === null) {
            window.requestAnimationFrame(() => {
                conversation.scrollTop = conversation.scrollHeight;
            });
        }
    }
    return {
        appendSpokenMessage,
        appendStreamToken,
        playSpokenButtonHtml,
        assistantMarkdown,
        gitStatusEntries,
        messageTime,
        renderConversation,
        renderQueueHandoffStatus,
        renderTelegramUpdateStatus,
        skillIconSvg,
        syncDurableTurnActivity,
        syncThreadSteps
    };
}

    document.addEventListener('click', (event) => {
        const node = event.target.closest?.('[data-thread-file-preview]');
        if (!node) return;
        try {
            const meta = JSON.parse(node.getAttribute('data-thread-file-preview') || '{}');
            if (window.DecisionsIncoming?.openFilePreview) window.DecisionsIncoming.openFilePreview(meta);
            else if (meta.url) window.open(meta.url, '_blank', 'noopener');
        } catch (_) {}
    });

