// Inline Swarm Deck rendered inside the unified Execution Rail.
// Surfaces parallel subagents directly in the conversation stream (instead of hiding
// them in the right-hand Overview card) with live tool icons, elapsed time, Steer, and Stop.

import { classifyToolKind, toolIconSvg } from './tool-icons.js?v=20261230-ux100x';

const ACTIVE_SUBAGENT_STATES = new Set(['running', 'queued', 'initializing', 'starting', 'active', 'working']);

function formatDuration(startedAt, finishedAt, formatSeconds) {
    if (!startedAt) return '';
    const startMs = Date.parse(String(startedAt));
    if (!Number.isFinite(startMs)) return '';
    const endMs = finishedAt ? Date.parse(String(finishedAt)) : Date.now();
    const secs = Math.max(1, Math.round(((Number.isFinite(endMs) ? endMs : Date.now()) - startMs) / 1000));
    return typeof formatSeconds === 'function' ? formatSeconds(secs, true) : `${secs}s`;
}

export function renderSwarmDeckHtml(subagents, { escapeHtml, formatSeconds, activityKey } = {}) {
    const list = Array.isArray(subagents) ? subagents.filter((s) => s && typeof s === 'object') : [];
    if (!list.length) return '';
    const esc = escapeHtml || ((v) => String(v ?? ''));

    const activeWorkers = list.filter((s) => ACTIVE_SUBAGENT_STATES.has(String(s.status || '').toLowerCase()));
    const failedWorkers = list.filter((s) => ['failed', 'error'].includes(String(s.status || '').toLowerCase()));
    const attentionWorkers = list.filter((s) =>
        ['failed', 'error', 'stopped', 'cancelled', 'canceled'].includes(String(s.status || '').toLowerCase()) ||
        Boolean(s.disagreement || s.contradicts_parent) ||
        String(s.integration_status || '').toLowerCase() === 'failed'
    );
    const doneCount = list.filter((s) => ['completed', 'done', 'succeeded'].includes(String(s.status || '').toLowerCase())).length;
    const isRunning = activeWorkers.length > 0;
    const hasFailure = failedWorkers.length > 0;
    const hasAttention = attentionWorkers.length > 0;

    const summaryLabel = isRunning
        ? `Swarm · ${activeWorkers.length} of ${list.length} running`
        : hasFailure
        ? `Swarm · ${doneCount} finished, ${failedWorkers.length} failed`
        : hasAttention
        ? `Swarm · ${doneCount} finished, ${attentionWorkers.length} need review`
        : `Swarm · ${list.length} ${list.length === 1 ? 'worker' : 'workers'} finished`;

    const rowsHtml = list
        .map((sub, idx) => {
            const id = String(sub.id || sub.subagent_id || `sub-${idx}`);
            const role = String(sub.role || sub.name || `Worker ${idx + 1}`);
            const status = String(sub.status || 'pending').toLowerCase();
            const active = ACTIVE_SUBAGENT_STATES.has(status);
            const failed = ['failed', 'error'].includes(status);
            const disagreement = Boolean(sub.disagreement || sub.contradicts_parent);
            const integrationFailed = String(sub.integration_status || '').toLowerCase() === 'failed';
            const needsAttention = failed || disagreement || integrationFailed || ['stopped', 'cancelled', 'canceled'].includes(status);
            const toolKind = classifyToolKind({
                tool_name: sub.current_tool || sub.tool_name || '',
                title: sub.current_action || sub.task || '',
                summary: sub.summary || '',
            });
            const actionText = String(sub.current_action || sub.summary || sub.task || (active ? 'Working...' : status)).trim();
            const elapsed = formatDuration(sub.started_at || sub.created_at, active ? null : sub.finished_at || sub.completed_at, formatSeconds);
            const model = String(sub.model || sub.backend || '').trim();
            const output = String(sub.findings || sub.output || sub.result_summary || sub.error || '').trim();
            const changedFiles = Array.isArray(sub.changed_files || sub.files_changed) ? (sub.changed_files || sub.files_changed).filter(Boolean) : [];
            const checks = Array.isArray(sub.checks) ? sub.checks.filter(Boolean) : [];

            const canSteer = active && sub.can_control !== false && sub.can_steer !== false && sub.capabilities?.steer !== false;
            const canStop = active && sub.can_control !== false && sub.can_stop !== false && sub.capabilities?.stop !== false;
            const controls = canSteer || canStop
                ? `<span class="swarm-lane-actions">
                        ${canSteer ? `<button type="button" class="swarm-lane-btn" data-swarm-steer-toggle="${esc(id)}" title="Send guidance to ${esc(role)}">Steer</button>` : ''}
                        ${canStop ? `<button type="button" class="swarm-lane-btn danger" data-swarm-stop="${esc(id)}" title="Stop ${esc(role)}">Stop</button>` : ''}
                   </span>`
                : '';

            const steerForm = canSteer
                ? `<form class="swarm-steer-form hidden" data-swarm-steer-form="${esc(id)}">
                        <input type="text" name="guidance" placeholder="Steer ${esc(role)}..." aria-label="Guidance for ${esc(role)}" required />
                        <button type="submit">Send</button>
                   </form>`
                : '';

            const flags = [
                disagreement ? '<span class="swarm-lane-flag" data-worker-flag="disagreement">Disagrees with parent</span>' : '',
                integrationFailed ? '<span class="swarm-lane-flag" data-worker-flag="integration-failed">Integration failed</span>' : '',
            ].filter(Boolean).join('');

            const filesHtml = changedFiles.length
                ? `<div class="swarm-lane-files" aria-label="Changed files">${changedFiles.map((path) => `<button type="button" class="inline-file-chip kind-file" data-file-peek-path="${esc(path)}" data-file-peek-line="1">${esc(String(path).split('/').pop() || path)}</button>`).join(' ')}</div>`
                : '';
            const checksHtml = checks.length
                ? `<ul class="swarm-lane-checks" aria-label="Worker checks">${checks.map((c) => `<li>${esc(typeof c === 'string' ? c : `${c.name || 'Check'}: ${c.status || 'recorded'}`)}</li>`).join('')}</ul>`
                : '';
            const detailBlock = output || filesHtml || checksHtml
                ? `<div class="swarm-lane-output">${filesHtml}${checksHtml}${output ? `<pre>${esc(output.slice(0, 1200))}</pre>` : ''}</div>`
                : '';

            const headHtml = `<span class="swarm-lane-status-dot status-${esc(status)}" aria-hidden="true"></span>
                <span class="swarm-lane-icon" aria-hidden="true">${toolIconSvg(active ? toolKind : 'swarm')}</span>
                <span class="swarm-lane-copy">
                    <strong>${esc(role)}</strong>
                    ${model ? `<small class="swarm-lane-model">${esc(model)}</small>` : ''}
                    ${flags}
                    <span class="swarm-lane-action-text">${esc(actionText)}</span>
                </span>
                ${elapsed ? `<span class="swarm-lane-elapsed">${esc(elapsed)}</span>` : ''}
                ${controls}`;

            if (!detailBlock) {
                return `<div class="swarm-lane status-${esc(status)}${needsAttention ? ' is-failed' : ''}" data-swarm-lane="${esc(id)}" data-patch-key="worker:${esc(id)}"><div class="swarm-lane-head">${headHtml}</div>${steerForm}</div>`;
            }
            const key = activityKey ? activityKey(`swarm-lane:${id}`) : `swarm-lane:${id}`;
            return `<details class="swarm-lane status-${esc(status)}${needsAttention ? ' is-failed' : ''}" data-swarm-lane="${esc(id)}" data-patch-key="worker:${esc(id)}" data-activity-key="${esc(key)}"${needsAttention ? ' open' : ''}>
                <summary class="swarm-lane-head">${headHtml}<span class="turn-activity-chevron" aria-hidden="true">›</span></summary>
                ${steerForm}
                ${detailBlock}
            </details>`;
        })
        .join('');

    const deckKey = activityKey ? activityKey('swarm-deck') : 'swarm-deck';
    return `<details class="swarm-deck${isRunning ? ' is-running' : ''}${hasAttention ? ' is-failed' : ''}" data-swarm-deck data-activity-key="${esc(deckKey)}"${isRunning || hasAttention ? ' open' : ''}>
        <summary class="swarm-deck-summary">
            <span class="swarm-deck-icon" aria-hidden="true">${toolIconSvg('swarm')}</span>
            <strong>${esc(summaryLabel)}</strong>
            <span class="turn-activity-chevron" aria-hidden="true">›</span>
        </summary>
        <div class="swarm-deck-lanes">${rowsHtml}</div>
    </details>`;
}
