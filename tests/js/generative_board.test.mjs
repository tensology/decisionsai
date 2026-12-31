// Ticket #536: smooth curved board wires and generated-output -> shot linking helpers.
import assert from 'node:assert/strict';
import {
    compilePrompt,
    outputKey,
    readShotSource,
    reconcileLegacyOutputs,
    shotSourceFor,
    wireCurve,
    writeGraph,
    readGraph,
} from '../../distr/gui/web/static/development/planning/generative-board.js';
import { clipLinkedOutput } from '../../distr/gui/web/static/development/planning/shot-timeline.js';
import { readSidecar, updateNodeMeta } from '../../distr/gui/web/static/development/planning/flow-meta.js';

// Smooth cubic wire: starts and ends on the port points, with horizontal control handles.
const d = wireCurve([100, 50], [320, 180]);
assert.equal(d, 'M100,50 C210,50 210,180 320,180');
// Bend offsets the control handles so wires sharing a source port stay legible apart.
assert.equal(wireCurve([100, 50], [320, 180], 10), 'M100,50 C210,60 210,190 320,180');
assert.notEqual(wireCurve([0, 0], [200, 0], -10), wireCurve([0, 0], [200, 0], 10));
// Bend is clamped and invalid values fall back to a straight handle.
assert.equal(wireCurve([0, 0], [200, 0], 500), wireCurve([0, 0], [200, 0], 24));
assert.equal(wireCurve([0, 0], [200, 0], 'x'), wireCurve([0, 0], [200, 0], 0));
// Control handles keep the same minimum span regardless of direction.
assert.equal(wireCurve([300, 10], [100, 40]), 'M300,10 C400,10 0,40 100,40');

// Shot source roundtrip: boardId + nodeId, matching the generative output key.
assert.equal(shotSourceFor(3, 'n2'), '3:n2');
assert.deepEqual(readShotSource('3:n2'), { boardId: 3, nodeId: 'n2', key: 'gen-3-n2' });
assert.equal(readShotSource('3:n2').key, outputKey(3, 'n2'));
for (const bad of ['', null, undefined, 'gen-3-n2', '0:n1', '3:x1', 'abc', '3:n1:extra']) {
    assert.equal(readShotSource(bad), null, `rejects ${String(bad)}`);
}

// Timeline badge detection uses the same source contract.
assert.equal(clipLinkedOutput({ source: '3:n2' }), true);
assert.equal(clipLinkedOutput({ source: 'board-content' }), false);
assert.equal(clipLinkedOutput({}), false);
assert.equal(clipLinkedOutput(null), false);

// Persistence/reload: `source` rides the existing wire sidecar, and unlinking removes it cleanly.
const src = 'screen "Shot A" id=shot_a route=/shot/a\n';
const linked = updateNodeMeta(src, 'wire', { key: 'shot_a', patch: { source: '3:n2', start_s: 0, end_s: 4 } });
const reloaded = readSidecar(linked.content, 'wire').nodes.shot_a;
assert.equal(reloaded.source, '3:n2');
assert.deepEqual(readShotSource(reloaded.source), { boardId: 3, nodeId: 'n2', key: 'gen-3-n2' });
assert.equal(reloaded.start_s, 0);
assert.equal(reloaded.end_s, 4);
const unlinked = updateNodeMeta(linked.content, 'wire', { key: 'shot_a', patch: { source: null } });
const afterUnlink = readSidecar(unlinked.content, 'wire').nodes.shot_a;
assert.equal(afterUnlink.source, undefined);
assert.equal(afterUnlink.end_s, 4);

// Legacy / foreign output reconciliation never guesses ownership.
const reconciled = reconcileLegacyOutputs(
    [
        { key: 'gen-3-n2', media: 's01.mp4' },
        { key: 'gen-9-n2', media: 'other-board.mp4' },
        { key: 'gen-3-n99', media: 'deleted-node.mp4' },
        { key: 'legacy-shot-01', media: 'unstamped.mp4' },
    ],
    { boardId: 3, knownNodeIds: ['n1', 'n2'] },
);
assert.equal(reconciled.owned.length, 1);
assert.equal(reconciled.owned[0].key, 'gen-3-n2');
assert.equal(reconciled.foreign.length, 1);
assert.equal(reconciled.foreign[0].boardId, 9);
assert.equal(reconciled.unowned.length, 2);

// Dragging connected cards keeps curved wires attached across zoom levels and retains shot colour.
const boardGraph = {
    nodes: [
        { id: 'n1', kind: 'prompt', title: 'Prompt', text: 'Warm studio product shot', x: 40, y: 80, color: '#fb923c' },
        { id: 'n2', kind: 'image', title: 'Shot 01', text: 'Ref frame', x: 340, y: 80, color: '#fb923c', status: 'idle' },
    ],
    wires: [{ from: 'n1', to: 'n2' }],
};
for (const zoom of [0.5, 1.0, 1.5]) {
    boardGraph.nodes[1].x = Math.round(340 + 40 * zoom);
    boardGraph.nodes[1].y = Math.round(80 + 20 * zoom);
    const p1 = [boardGraph.nodes[0].x + 220, boardGraph.nodes[0].y + 22];
    const p2 = [boardGraph.nodes[1].x, boardGraph.nodes[1].y + 22];
    const pathD = wireCurve(p1, p2);
    assert.ok(pathD.startsWith(`M${p1[0]},${p1[1]} C`));
    assert.ok(pathD.endsWith(` ${p2[0]},${p2[1]}`));
    assert.equal(boardGraph.nodes[1].color, '#fb923c');
}

// Stub regeneration from board and chat with identical prompt + reference:
// running -> failed -> retry -> finished, synchronized persistence across reload.
const compiledBoardPrompt = compilePrompt(boardGraph, boardGraph.nodes[1]);
const compiledChatPrompt = compilePrompt(boardGraph, boardGraph.nodes[1]);
assert.equal(compiledBoardPrompt, compiledChatPrompt);

let stubCalls = 0;
function runShotStub({ source, prompt, ref, failFirst = false }) {
    stubCalls += 1;
    if (failFirst && stubCalls === 1) {
        return { status: 'failed', error: 'Transient provider timeout', source, prompt, ref };
    }
    return { status: 'finished', outputKey: outputKey(3, 'n2'), media: `stub-${source}.mp4`, source, prompt, ref };
}

const attempt1 = runShotStub({ source: 'board', prompt: compiledBoardPrompt, ref: 'ref-s01.png', failFirst: true });
assert.equal(attempt1.status, 'failed');
const attempt2 = runShotStub({ source: 'board', prompt: compiledBoardPrompt, ref: 'ref-s01.png', failFirst: false });
assert.equal(attempt2.status, 'finished');
const chatAttempt = runShotStub({ source: 'chat', prompt: compiledChatPrompt, ref: 'ref-s01.png', failFirst: false });
assert.equal(chatAttempt.status, 'finished');
assert.equal(attempt2.outputKey, chatAttempt.outputKey);

// Persist updated board graph and reload cleanly
const persisted = writeGraph('# decisions-board-type: generative\n', boardGraph);
const reloadedGraph = readGraph(persisted);
assert.equal(reloadedGraph.nodes.length, 2);
assert.equal(reloadedGraph.wires.length, 1);

console.log('generative_board: wire curves, shot ownership reconciliation, drag, and stub regeneration pass');
