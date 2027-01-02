import test from 'node:test';
import assert from 'node:assert/strict';
import { JSDOM } from '/tmp/jsdom-test/node_modules/jsdom/lib/api.js';
import { checkpointGateAwaitingApproval, presentedRunStatus } from '../../distr/gui/web/static/development/threads/transcript/execution-state.js';

function installDom() {
    const dom = new JSDOM(`<!doctype html><html><body>
        <div id="studio-empty"></div>
        <main id="conversation"><div id="message-list"></div></main>
        <div id="thread-telegram-status" class="hidden"></div>
        <div id="thread-queue-handoff"></div>
        <div id="thread-attachment-warning" class="hidden"></div>
        <button id="thread-scroll-bottom" class="hidden"></button>
        <span id="thread-scroll-bottom-dot" class="hidden"></span>
    </body></html>`, { url: 'http://127.0.0.1/development/' });
    const { window } = dom;
    for (const key of ['window', 'document', 'HTMLElement', 'Node', 'CustomEvent', 'localStorage', 'getComputedStyle']) {
        globalThis[key] = window[key];
    }
    const raf = (cb) => setTimeout(cb, 0);
    globalThis.requestAnimationFrame = raf;
    window.requestAnimationFrame = raf;
    window.DecisionsAssistantIdentity = { html: () => '<img alt="assistant" src="/avatar.png">' };
    return window;
}

function escapeHtml(value) {
    return String(value || '').replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
}

async function renderThread({ run, chat, workflow = null, workflowRun = null, interactions = [] }) {
    const window = installDom();
    const { createThreadsTranscript } = await import('../../distr/gui/web/static/development/threads/transcript/index.js');
    const context = {
        currentChat: chat,
        currentRun: run,
        currentWorkflow: workflow,
        currentWorkflowRun: workflowRun,
        controlState: { interactions, controls: {} },
    };
    const actions = {
        escapeHtml,
        bindConversationActions() {},
        isActiveAgentRun: (item) => ['initializing', 'queued', 'running', 'waiting', 'paused'].includes(String(item?.status || '')),
        workflowRunId: (item) => item && !item.direct ? Number(item.run_id ?? item.id) || null : null,
        workflowStepList: (item) => item?.steps || [],
        statusLabel: (status) => ({ running: 'Implementing', waiting: 'Waiting for input' }[status] || status),
        formatSeconds: (value) => `${value}s`,
        actionLabel: (action) => action,
        api: async () => ({}),
        toast() {},
        refreshShell: async () => {},
    };
    const transcript = createThreadsTranscript({
        context,
        actions,
        el: (id) => window.document.getElementById(id),
    });
    transcript.renderConversation(chat);
    return window.document.getElementById('message-list');
}

const workflow = {
    id: 436,
    name: 'Ticket workflow',
    steps: [{ id: 2191, name: 'Plan', position: 0 }, { id: 2192, name: 'Implement', position: 1 }],
};

test('active workflow run with no turn content renders no empty active-turn avatar', async () => {
    const run = {
        id: 468, run_id: 468, workflow_id: 436, chat_id: 6835, status: 'running',
        current_step_id: 2191, started_at: new Date().toISOString(),
    };
    const list = await renderThread({
        run,
        workflow,
        workflowRun: run,
        chat: { id: 6835, messages: [{ role: 'user', chat_row_id: 1, content: 'Start ticket 535' }], turns: [] },
    });
    assert.equal(list.querySelectorAll('.studio-message.active-turn').length, 0);
    assert.equal(list.querySelectorAll('.active-turn .message-avatar').length, 0);
    assert.ok(list.querySelector('[data-workflow-runner="live"]'));
});

test('active run with a streamed draft, events, or approval renders the avatar row', async () => {
    const draftList = await renderThread({
        run: { status: 'running', streamed_output: 'Working through the plan.' },
        chat: { id: 17, messages: [], turns: [], active_turn: { events: [] } },
    });
    assert.equal(draftList.querySelectorAll('.studio-message.active-turn').length, 1);
    assert.ok(draftList.querySelector('.active-turn .message-avatar'));
    assert.match(draftList.textContent, /Working through the plan/);

    const eventList = await renderThread({
        run: { status: 'running' },
        chat: {
            id: 17, messages: [], turns: [],
            active_turn: { events: [{ event_id: 'e1', event_type: 'tool_started', status: 'running', title: 'Read', metadata: { tool_name: 'read_file' } }] },
        },
    });
    assert.equal(eventList.querySelectorAll('.studio-message.active-turn').length, 1);
    assert.ok(eventList.querySelector('.active-turn .message-avatar'));

    const approvalList = await renderThread({
        run: { status: 'running' },
        chat: {
            id: 17, messages: [], turns: [],
            active_turn: { events: [{ event_id: 'a1', metadata: { approval_request: { request_id: 'req-1', status: 'pending', tool: 'shell', action: 'run', summary: 'Allow command' } } }] },
        },
    });
    assert.equal(approvalList.querySelectorAll('.studio-message.active-turn').length, 1);
    assert.ok(approvalList.querySelector('.active-turn .message-avatar'));
    assert.ok(approvalList.querySelector('[data-dev-approval="req-1"]'));
});

test('inactive run transcript stays unchanged and does not invent an active-turn row', async () => {
    const list = await renderThread({
        run: { status: 'completed' },
        chat: {
            id: 17,
            messages: [
                { role: 'user', chat_row_id: 1, content: 'Please summarize' },
                { role: 'assistant', chat_row_id: 2, content: 'Here is the summary.' },
            ],
            turns: [],
        },
    });
    assert.equal(list.querySelectorAll('.studio-message.active-turn').length, 0);
    assert.match(list.textContent, /Here is the summary/);
});

test('gate wait stored as running is presented as waiting and exposes approval actions', async () => {
    const run = {
        id: 468, run_id: 468, workflow_id: 436, chat_id: 6835, status: 'running',
        waiting_kind: 'run_briefing', last_checkpoint_gate: 'run_briefing', pending_first_step_id: 2191,
        current_step_id: 2191, started_at: new Date().toISOString(),
        approval_decision: { title: 'Start work on ticket 535?', recommendation: 'Yes — start with the first step.' },
        run_briefing_text: 'Start work on ticket 535?',
    };
    assert.equal(checkpointGateAwaitingApproval(run), true);
    assert.equal(presentedRunStatus(run), 'waiting');
    const list = await renderThread({
        run,
        workflow,
        workflowRun: run,
        interactions: [{
            token: 'tok-468', run_id: 468, kind: 'run_briefing',
            allowed_actions: ['approve', 'stop', 'feedback'],
            briefing: 'Start work on ticket 535?',
        }],
        chat: { id: 6835, messages: [{ role: 'user', chat_row_id: 1, content: 'Start ticket 535' }], turns: [] },
    });
    const runner = list.querySelector('[data-workflow-runner="live"]');
    assert.ok(runner);
    assert.match(runner.textContent, /Awaiting gate|Awaiting approval|Go|Approve/);
    assert.ok(runner.querySelector('[data-workflow-interaction-action="approve"], [data-workflow-gate-continue]'));
    assert.equal(list.querySelectorAll('.studio-message.active-turn .message-avatar').length, 0);
});
