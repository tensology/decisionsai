// Ticket #536: smooth curved board wires and generated-output -> shot linking helpers.
import assert from 'node:assert/strict';
import { outputKey, readShotSource, shotSourceFor, wireCurve } from '../../distr/gui/web/static/development/planning/generative-board.js';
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

console.log('generative_board: wire curves, shot source links, and sidecar roundtrip pass');
