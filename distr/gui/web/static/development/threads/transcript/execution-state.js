// Presentation boundary for durable execution snapshots. Never infer a passed
// step from its position: workflows can branch, retry and revisit earlier steps.
const RUNNING = new Set(['initializing', 'queued', 'running', 'active', 'in_progress', 'starting', 'working']);
const SUCCESS = new Set(['completed', 'completed_noop', 'success', 'succeeded', 'done', 'passed']);
const STOPPED = new Set(['cancelled', 'canceled', 'stopped']);
const CHECKPOINT_GATES = new Set([
    'run_briefing', 'step_review', 'approval', 'pre_execution_approval', 'route_approval',
    'provider_preflight', 'verification_review', 'deploy_assist', 'start_approval',
    'human_checkpoint', 'qualification_telegram_approval',
]);
const TERMINAL = new Set(['completed', 'completed_noop', 'failed', 'cancelled', 'canceled', 'stopped']);

/** True when a live run is still sitting at a human checkpoint gate. */
export function checkpointGateAwaitingApproval(run = {}) {
    const status = String(run?.status || '').toLowerCase();
    if (TERMINAL.has(status)) return false;
    const kind = String(run?.waiting_kind || run?.run_data?.waiting_kind || '').toLowerCase();
    const gate = String(run?.last_checkpoint_gate || run?.run_data?.last_checkpoint_gate || '').toLowerCase();
    if (CHECKPOINT_GATES.has(kind)) return true;
    const pending = run?.pending_first_step_id || run?.pending_next_step_id
        || run?.run_data?.pending_first_step_id || run?.run_data?.pending_next_step_id;
    return Boolean(pending && (CHECKPOINT_GATES.has(gate) || !kind || kind === gate));
}

/** Present gate-blocked runs as waiting even if the stored status is still running. */
export function presentedRunStatus(run = {}, fallback = '') {
    const status = String(run?.status || fallback || '').toLowerCase();
    if (checkpointGateAwaitingApproval({ ...run, status })) return 'waiting';
    return status;
}

export function executionStatus(value) {
    const status = String(value || '').toLowerCase();
    if (SUCCESS.has(status)) return 'done';
    if (STOPPED.has(status)) return 'stopped';
    if (RUNNING.has(status)) return 'running';
    if (['failed', 'error'].includes(status)) return 'failed';
    if (['waiting', 'paused', 'blocked', 'held', 'needs_input'].includes(status)) return 'waiting';
    if (['partial', 'incomplete', 'unverified'].includes(status)) return 'partial';
    if (status === 'stopping') return 'stopping';
    return 'pending';
}

export function executionLabel(status) {
    return { running: 'Working', done: 'Completed', stopped: 'Stopped', failed: 'Needs attention',
        waiting: 'Needs input', partial: 'Incomplete', stopping: 'Stopping', pending: 'Not started' }[executionStatus(status) === 'pending' ? status : executionStatus(status)] || 'Not started';
}

export function workflowSteps(steps, run = {}, event = {}) {
    const receipts = Array.isArray(run.step_results) ? run.step_results : [];
    const latest = new Map();
    for (const receipt of receipts) latest.set(String(receipt.step_id), receipt);
    const state = executionStatus(presentedRunStatus(run, event.status) || event.status);
    const current = String(run.current_step_id || run.step_id || event.step_id || '');
    return steps.map((step) => {
        const receipt = latest.get(String(step.id));
        let status = receipt ? executionStatus(receipt.status) : 'pending';
        // Definition-level status belongs to another run. Only run receipts count.
        if (String(step.id) === current && state !== 'done') status = state;
        if (status === 'pending' && receipt?.status === 'skipped') status = 'skipped';
        return { ...step, status, result: receipt || null, attempts: receipts.filter(r => String(r.step_id) === String(step.id)).length };
    });
}

export function uniqueExecutionEvents(events = []) {
    const byId = new Map();
    for (const [index, event] of events.entries()) {
        if (!event || typeof event !== 'object') continue;
        const id = event.event_id ?? event.id;
        byId.set(id == null ? `unkeyed:${index}` : String(id), event);
    }
    return [...byId.values()];
}

export function executionOutcome(run = {}, steps = [], workers = []) {
    const status = executionStatus(presentedRunStatus(run) || run.status);
    const workerList = Array.isArray(workers) ? workers : [];
    const failedWorkers = workerList.filter(w => executionStatus(w.status) === 'failed');
    const stoppedWorkers = workerList.filter(w => executionStatus(w.status) === 'stopped');
    const disagreeingWorkers = workerList.filter(w => Boolean(w.disagreement || w.contradicts_parent));
    const integrationFailed = Boolean(
        run.integration_check?.passed === false ||
        String(run.integration_status || '').toLowerCase() === 'failed' ||
        workerList.some(w => String(w.integration_status || '').toLowerCase() === 'failed')
    );
    const hasDisagreement = Boolean(run.worker_disagreement || disagreeingWorkers.length > 0);
    const unfinished = steps.filter(s => !['done', 'skipped'].includes(s.status));
    const verification = run.verification || run.output_packet?.audit || run.result_packet?.audit || {};
    const checkStatus = String(verification.status || '').toLowerCase();
    const verificationFailed = verification.passed === false || verification.ok === false || ['failed', 'error', 'rejected'].includes(checkStatus);
    const verificationPassed = verification.passed === true || verification.ok === true || ['passed', 'verified'].includes(checkStatus);
    const inconsistent = status === 'done' && (
        verificationFailed ||
        failedWorkers.length > 0 ||
        stoppedWorkers.length > 0 ||
        hasDisagreement ||
        integrationFailed ||
        unfinished.length > 0
    );
    return {
        status: inconsistent ? 'partial' : status,
        label: inconsistent ? 'Execution finished, review incomplete' : executionLabel(status),
        verification: verificationFailed ? 'failed' : verificationPassed ? 'passed' : 'unknown',
        unfinished, failedWorkers, stoppedWorkers, disagreeingWorkers, hasDisagreement, integrationFailed,
    };
}

export function executionRecoverySummary(run = {}, steps = [], outcome = null, reviewFiles = []) {
    const resolved = outcome || executionOutcome(run, steps);
    const receipts = Array.isArray(run.step_results) ? run.step_results : [];
    const failedReceiptsByStep = new Map();
    for (const receipt of receipts) {
        if (executionStatus(receipt?.status) === 'failed') {
            const key = String(receipt.step_id);
            const list = failedReceiptsByStep.get(key) || [];
            list.push(receipt);
            failedReceiptsByStep.set(key, list);
        }
    }
    const stepNameById = new Map(steps.map((step) => [String(step.id), step.name || step.title || `Step ${step.id}`]));
    let repeatedBlocker = null;
    for (const [stepId, failedList] of failedReceiptsByStep.entries()) {
        if (failedList.length >= 2) {
            const prev = String(failedList[failedList.length - 2]?.output || '').trim().replace(/\s+/g, ' ');
            const latest = String(failedList[failedList.length - 1]?.output || '').trim().replace(/\s+/g, ' ');
            repeatedBlocker = {
                stepId,
                stepName: stepNameById.get(stepId) || `Step ${stepId}`,
                attempts: failedList.length,
                sameFinding: Boolean(prev && latest && prev === latest),
                latestOutput: String(failedList[failedList.length - 1]?.output || '').trim(),
            };
        }
    }
    const failedSteps = steps.filter((step) => step.status === 'failed');
    const latestFailedReceipt = [...receipts].reverse().find((r) => executionStatus(r?.status) === 'failed');
    const lastFinding = String(
        latestFailedReceipt?.output ||
        run?.summary ||
        run?.error ||
        ''
    ).trim();
    const changesMadeCount = Array.isArray(reviewFiles) ? reviewFiles.length : 0;
    const changesWithoutVerification =
        changesMadeCount > 0 && (resolved.status !== 'done' || resolved.verification !== 'passed');
    const checkpointResumeSupported = Boolean(run?.checkpoint_resume_supported);
    return {
        status: resolved.status,
        label: resolved.label,
        failedCriterion: failedSteps.map((s) => s.name || s.title).filter(Boolean)[0] || (repeatedBlocker?.stepName || ''),
        lastFinding: lastFinding.length > 260 ? `${lastFinding.slice(0, 257)}...` : lastFinding,
        repeatedBlocker,
        changesMadeCount,
        changesWithoutVerification,
        unfinished: resolved.unfinished.map((step) => step.name || step.title).filter(Boolean),
        failedWorkersCount: resolved.failedWorkers.length,
        stoppedWorkersCount: (resolved.stoppedWorkers || []).length,
        hasDisagreement: Boolean(resolved.hasDisagreement),
        integrationFailed: Boolean(resolved.integrationFailed),
        continuationMode: checkpointResumeSupported ? 'checkpoint' : 'rerun',
        continuationNote: checkpointResumeSupported
            ? 'Resume continues from the last verified checkpoint.'
            : 'Checkpoint resume is not available for this run; retrying starts a new attempt.',
    };
}

// Transport metadata is optional for compatibility. When present, stale/replayed
// deltas are ignored and a sequence gap asks the caller for a durable refresh.
export function createEventCursor(limit = 512) {
    const seen = new Set();
    const sequences = new Map();
    return {
        accept(message) {
            const id = message.event_id;
            if (id != null && seen.has(String(id))) return { accept: false, gap: false };
            const sequence = Number(message.sequence ?? message.revision);
            const key = String(message.run_id || message.execution?.job_id || message.execution?.id || message.turn_id || message.event || 'thread');
            const previous = sequences.get(key);
            const ordered = message.sequence != null || message.revision != null;
            if (ordered && Number.isFinite(sequence) && previous != null && sequence <= previous) return { accept: false, gap: false };
            const gap = ordered && previous != null && sequence > previous + 1;
            if (ordered && Number.isFinite(sequence)) sequences.set(key, sequence);
            if (id != null) {
                seen.add(String(id));
                if (seen.size > limit) seen.delete(seen.values().next().value);
            }
            if (sequences.size > limit) sequences.delete(sequences.keys().next().value);
            return { accept: true, gap };
        },
    };
}
