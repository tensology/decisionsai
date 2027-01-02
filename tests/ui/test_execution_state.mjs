import test from 'node:test';
import assert from 'node:assert/strict';
import { checkpointGateAwaitingApproval, executionStatus, presentedRunStatus, workflowSteps, executionOutcome, executionRecoverySummary, uniqueExecutionEvents, createEventCursor } from '../../distr/gui/web/static/development/threads/transcript/execution-state.js';
import { renderSwarmDeckHtml } from '../../distr/gui/web/static/development/threads/transcript/swarm-deck.js';
import { splitProgressUpdates, separateStructuredProgress, renderProgressTimelineHtml } from '../../distr/gui/web/static/development/threads/transcript/response-formatter.js';

const definitions = [{id: 1, name: 'Inspect', status: 'passed'}, {id: 2, name: 'Implement'}, {id: 3, name: 'Verify'}];
test('cancelled workflows retain successful receipts and expose untouched steps', () => {
    for (const status of ['cancelled', 'canceled', 'stopped']) {
        const steps = workflowSteps(definitions, {status, current_step_id: 2, step_results: [{step_id: 1, status: 'passed'}]});
        assert.deepEqual(steps.map(s => s.status), ['done', 'stopped', 'pending']);
        assert.equal(executionOutcome({status}, steps).status, 'stopped');
    }
});
test('loop attempts use the latest receipt, not checklist position or another run definition', () => {
    const steps = workflowSteps(definitions, {status: 'running', current_step_id: 1, step_results: [
        {step_id: 2, status: 'passed'}, {step_id: 3, status: 'failed'}, {step_id: 3, status: 'passed'},
    ]});
    assert.deepEqual(steps.map(s => s.status), ['running', 'done', 'done']);
    assert.equal(steps[2].attempts, 2);
    assert.deepEqual(workflowSteps(definitions, {status: 'running', current_step_id: 3}).map(s => s.status), ['pending', 'pending', 'running']);
});
test('worker failures and missing/failed verification cannot masquerade as full completion', () => {
    const steps = workflowSteps(definitions, {status: 'completed', step_results: definitions.map(s => ({step_id: s.id, status: 'passed'}))});
    assert.equal(executionOutcome({status: 'completed'}, steps).status, 'done');
    assert.equal(executionOutcome({status: 'completed'}, steps).verification, 'unknown');
    assert.equal(executionOutcome({status: 'completed', verification: {passed:false}}, steps).status, 'partial');
    assert.equal(executionOutcome({status: 'completed'}, steps, [{status: 'failed'}]).status, 'partial');
    assert.equal(executionOutcome({status: 'completed'}, steps.slice(0,2).concat({status:'pending'})).status, 'partial');
    assert.equal(executionStatus('unverified'), 'partial');
});
test('duplicate event delivery preserves one action while retaining anonymous events', () => {
    assert.deepEqual(uniqueExecutionEvents([{event_id: 'a', status:'running'}, {event_id:'a',status:'done'}, {title:'read'}, {title:'read'}]),
        [{event_id:'a',status:'done'},{title:'read'},{title:'read'}]);
});
test('ordered transport rejects replay and stale deltas and signals sequence gaps', () => {
    const cursor = createEventCursor();
    const event = (sequence, event_id) => ({run_id:44, sequence, event_id});
    assert.deepEqual(cursor.accept(event(1,'a')), {accept:true,gap:false});
    assert.deepEqual(cursor.accept(event(1,'a')), {accept:false,gap:false});
    assert.deepEqual(cursor.accept(event(3,'c')), {accept:true,gap:true});
    assert.deepEqual(cursor.accept(event(2,'b')), {accept:false,gap:false});
    assert.deepEqual(cursor.accept({event:'stream_token',token:'a'}), {accept:true,gap:false});
    assert.deepEqual(cursor.accept({run_id:45,sequence:1,event_id:'other'}), {accept:true,gap:false});
});
test('legacy compatibility never strips code, quoted examples, unfinished progress or explanatory prose', () => {
    for (const raw of [
        'Example: 10% done. Read.100% done. Write.',
        '```text\n10% done. Read.100% done. Write.\n```',
        '> 10% done. Read.100% done. Write.',
        '10% done. Read.40% done. Still reading.',
        '90% done. Read.10% done. Write.100% done. End.',
    ]) assert.deepEqual(splitProgressUpdates(raw), {progress:[],body:raw});
});
test('structured progress takes priority over legacy regex and live streams never run legacy regexes', () => {
    const raw = '10% done. Checking.100% done. Finished.';
    const structured = separateStructuredProgress(raw, {
        structuredProgress: [{ pct: 50, text: 'Ran checks' }],
        isLive: false,
    });
    assert.equal(structured.provenance, 'structured');
    assert.equal(structured.body, raw);
    assert.deepEqual(structured.progress, [{ pct: 50, text: 'Ran checks' }]);
    assert.ok(renderProgressTimelineHtml(structured.progress, { provenance: structured.provenance }).includes('data-progress-provenance="structured"'));

    const live = separateStructuredProgress(raw, { isLive: true });
    assert.equal(live.provenance, 'none');
    assert.deepEqual(live.progress, []);
    assert.equal(live.body, raw);

    const legacy = separateStructuredProgress(raw, { isLive: false });
    assert.equal(legacy.provenance, 'legacy');
    assert.equal(legacy.progress.length, 1);
    assert.equal(legacy.body, 'Finished.');
});
test('recovery summary detects repeated validation blockers, unverified changes, and honest continuation mode', () => {
    const run = {
        status: 'failed',
        current_step_id: 3,
        step_results: [
            { step_id: 1, status: 'passed', output: 'Inspected' },
            { step_id: 2, status: 'passed', output: 'Edited app.py' },
            { step_id: 3, status: 'failed', output: 'AssertionError: total mismatch' },
            { step_id: 3, status: 'failed', output: 'AssertionError: total mismatch' },
        ],
    };
    const steps = workflowSteps(definitions, run);
    const outcome = executionOutcome(run, steps);
    const summary = executionRecoverySummary(run, steps, outcome, [{ path: 'app.py' }, { path: 'lib.py' }]);
    assert.equal(summary.changesMadeCount, 2);
    assert.equal(summary.changesWithoutVerification, true);
    assert.equal(summary.repeatedBlocker.stepName, 'Verify');
    assert.equal(summary.repeatedBlocker.attempts, 2);
    assert.equal(summary.repeatedBlocker.sameFinding, true);
    assert.equal(summary.continuationMode, 'rerun');
    assert.ok(summary.continuationNote.includes('retrying starts a new attempt'));

    const changedFindingRun = {
        ...run,
        checkpoint_resume_supported: true,
        step_results: [
            ...run.step_results.slice(0, 3),
            { step_id: 3, status: 'failed', output: 'TimeoutError: checkout API' },
        ],
    };
    const changed = executionRecoverySummary(changedFindingRun, workflowSteps(definitions, changedFindingRun), null, []);
    assert.equal(changed.repeatedBlocker.sameFinding, false);
    assert.equal(changed.changesWithoutVerification, false);
    assert.equal(changed.continuationMode, 'checkpoint');
});
test('worker disagreement, cancellation, integration failure, and fine-grained capability gating', () => {
    const steps = workflowSteps(definitions, { status: 'completed', step_results: definitions.map(s => ({ step_id: s.id, status: 'passed' })) });
    assert.equal(executionOutcome({ status: 'completed' }, steps, [{ status: 'stopped' }]).status, 'partial');
    assert.equal(executionOutcome({ status: 'completed' }, steps, [{ status: 'completed', disagreement: true }]).status, 'partial');
    assert.equal(executionOutcome({ status: 'completed' }, steps, [{ status: 'completed', integration_status: 'failed' }]).status, 'partial');
    assert.equal(executionOutcome({ status: 'completed', integration_check: { passed: false } }, steps, [{ status: 'completed' }]).status, 'partial');

    const html = renderSwarmDeckHtml([
        { id: 'w1', role: 'Reviewer', status: 'running', capabilities: { steer: false, stop: true }, current_action: 'Checking diff' },
        { id: 'w2', role: 'Verifier', status: 'completed', disagreement: true, integration_status: 'failed', changed_files: ['app.py'], checks: [{ name: 'pytest', status: 'failed' }], findings: 'Checkout total still fails on empty basket' },
    ]);
    assert.ok(!html.includes('data-swarm-steer-toggle="w1"'));
    assert.ok(html.includes('data-swarm-stop="w1"'));
    assert.ok(html.includes('data-worker-flag="disagreement"'));
    assert.ok(html.includes('data-worker-flag="integration-failed"'));
    assert.ok(html.includes('data-file-peek-path="app.py"'));
    assert.ok(html.includes('pytest: failed'));
});
test('checkpoint gates stored as running present as waiting and mark the current step awaiting', () => {
    const run = { status: 'running', waiting_kind: 'run_briefing', last_checkpoint_gate: 'run_briefing', pending_first_step_id: 1, current_step_id: 1 };
    assert.equal(checkpointGateAwaitingApproval(run), true);
    assert.equal(presentedRunStatus(run), 'waiting');
    assert.deepEqual(workflowSteps(definitions, run).map(s => s.status), ['waiting', 'pending', 'pending']);
    assert.equal(executionOutcome(run, workflowSteps(definitions, run)).status, 'waiting');
    const resumed = { status: 'running', last_checkpoint_gate: 'run_briefing', current_step_id: 1 };
    assert.equal(checkpointGateAwaitingApproval(resumed), false);
    assert.equal(presentedRunStatus(resumed), 'running');
});
