// Unified Execution Rail: consolidates steps checklist, workflow progress/loops,
// live tool stream, and inline Swarm Deck into one compact, auto-collapsing component.

import { toolIconSvg } from './tool-icons.js?v=20261230-ux100x';
import { renderSwarmDeckHtml } from './swarm-deck.js?v=20261230-ux100x';
import { executionStatus, executionLabel } from './execution-state.js';

export function stepGlyphHtml(status) {
    const st = String(status || 'pending').toLowerCase();
    if (st === 'done' || st === 'completed' || st === 'succeeded') {
        return '<span class="exec-rail-glyph is-done" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="8" r="6"></circle><path d="M5.4 8.1l1.7 1.7 3.6-3.7"></path></svg></span>';
    }
    if (st === 'in_progress' || st === 'running' || st === 'active') {
        return '<span class="exec-rail-glyph is-running" aria-hidden="true"><span class="exec-rail-spinner"></span></span>';
    }
    if (st === 'failed' || st === 'error') {
        return '<span class="exec-rail-glyph is-failed" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"><circle cx="8" cy="8" r="6"></circle><path d="M5.8 5.8l4.4 4.4M10.2 5.8l-4.4 4.4"></path></svg></span>';
    }
    if (['waiting', 'paused', 'blocked', 'stopped', 'stopping', 'partial'].includes(st)) {
        return '<span class="exec-rail-glyph is-waiting" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round"><circle cx="8" cy="8" r="6"></circle><path d="M6.5 5.8v4.4M9.5 5.8v4.4"></path></svg></span>';
    }
    return '<span class="exec-rail-glyph is-pending" aria-hidden="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.45"><circle cx="8" cy="8" r="6"></circle></svg></span>';
}

export function renderUnifiedExecutionRailHtml({
    key,
    title,
    subtitle = '',
    status = 'running', // 'running' | 'waiting' | 'failed' | 'done'
    steps = [],
    loopPass = 0,
    loopMax = 0,
    elapsedText = '',
    eventRowsHtml = '',
    eventCount = 0,
    subagents = [],
    currentCommand = '',
    filesEditedCount = 0,
    openByDefault = false,
    bodyHtml = null,
    escapeHtml,
    formatSeconds,
    activityKey,
} = {}) {
    const esc = escapeHtml || ((v) => String(v ?? ''));
    const normStatus = executionStatus(status);
    const isRunning = normStatus === 'running' || normStatus === 'stopping';
    const isFailed = ['failed', 'error'].includes(normStatus);
    const isWaiting = normStatus === 'waiting';

    const stepList = Array.isArray(steps) ? steps : [];
    const doneSteps = stepList.filter((s) => ['done', 'completed', 'succeeded'].includes(String(s.status || '').toLowerCase())).length;

    const metaParts = [];
    if (stepList.length > 0) {
        metaParts.push(`${doneSteps}/${stepList.length} ${stepList.length === 1 ? 'step' : 'steps'}`);
    } else if (eventCount > 0) {
        metaParts.push(`${eventCount} ${eventCount === 1 ? 'action' : 'actions'}`);
    }
    if (loopPass > 1) {
        metaParts.push(loopMax > 0 ? `Pass ${loopPass}/${loopMax}` : `Pass ${loopPass}`);
    }
    if (elapsedText) {
        metaParts.push(elapsedText);
    }
    if (!isRunning && filesEditedCount > 0) {
        metaParts.push(`${filesEditedCount} ${filesEditedCount === 1 ? 'file' : 'files'} edited`);
    }

    const stepsChunkHtml = stepList.length
        ? `<ol class="exec-rail-steps" aria-label="Execution steps">${stepList
              .map((step) => {
                  const st = String(step.status || 'pending').toLowerCase();
                  return `<li class="exec-rail-step status-${esc(st)}">${stepGlyphHtml(st)}<span class="exec-rail-step-title">${esc(step.title || step.name || 'Step')}</span></li>`;
              })
              .join('')}</ol>`
        : '';

    const swarmHtml = renderSwarmDeckHtml(subagents, { escapeHtml: esc, formatSeconds, activityKey });

    const commandHtml = currentCommand
        ? `<div class="exec-rail-active-cmd">${toolIconSvg('commands')}<code>${esc(currentCommand)}</code></div>`
        : '';

    const shouldOpen = openByDefault || isRunning || isFailed || isWaiting || normStatus === 'partial' || normStatus === 'stopped';
    const headIcon = isRunning
        ? '<span class="exec-rail-spinner" aria-hidden="true"></span>'
        : isFailed
        ? stepGlyphHtml('failed')
        : isWaiting
        ? stepGlyphHtml('waiting')
        : stepGlyphHtml(normStatus);

    return `<details class="exec-rail status-${esc(normStatus)}${isRunning ? ' live-activity' : ' turn-activity-timeline'}" data-exec-rail data-execution-status="${esc(normStatus)}" data-patch-key="${esc(key || 'exec-rail')}" data-activity-key="${esc(key || 'exec-rail')}"${shouldOpen ? ' open' : ''}>
        <summary class="exec-rail-summary">
            <span class="exec-rail-head-left">
                ${headIcon}
                <strong class="exec-rail-title">${esc(title || executionLabel(normStatus))}</strong>
                ${subtitle ? `<span class="exec-rail-subtitle">${esc(subtitle)}</span>` : ''}
            </span>
            <span class="exec-rail-head-right">
                ${metaParts.length ? `<span class="exec-rail-meta">${esc(metaParts.join(' · '))}</span>` : ''}
                <span class="turn-activity-chevron" aria-hidden="true">›</span>
            </span>
        </summary>
        <div class="exec-rail-body">
            ${bodyHtml !== null ? bodyHtml : `${stepsChunkHtml}
            ${swarmHtml}
            ${eventRowsHtml ? `<div class="turn-event-stream turn-tree-rail">${eventRowsHtml}</div>` : isRunning && !stepsChunkHtml && !swarmHtml ? '<p class="activity-empty">Starting up...</p>' : ''}
            ${commandHtml}`}
        </div>
    </details>`;
}
