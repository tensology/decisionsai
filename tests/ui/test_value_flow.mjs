import test from 'node:test';
import assert from 'node:assert/strict';

import {
    createValueFlow,
    connectFlowNodes,
    spliceNodeIntoWire,
} from '../../distr/gui/web/static/development/planning/value-flow-canvas.js';

test('Phase 5: Value-Flow chains Order Help trigger -> Value Rule -> ERD Write -> Outcome and splices cleanly', () => {
    const graph = createValueFlow({
        nodes: [
            { id: 'trig_help', kind: 'trigger', title: 'Submit Help Request', pageKey: 'order-help', layerId: 'btn-submit', x: 40, y: 80 },
            { id: 'rule_owner', kind: 'value_rule', title: 'Verify Order Ownership', x: 320, y: 80 },
            { id: 'erd_ticket', kind: 'data_erd', title: 'Create Support Ticket', erdTable: 'support_tickets', x: 600, y: 80 },
            { id: 'ai_triage', kind: 'ai_skill', title: 'Triage Priority', skill: 'support-triage', x: 460, y: 240 },
            { id: 'out_done', kind: 'outcome', title: 'Show Confirmation', pageKey: 'order-help', x: 880, y: 80 },
        ],
    });

    const w1 = connectFlowNodes(graph, 'trig_help', 'rule_owner', 'record');
    assert.equal(w1.ok, true);
    const w2 = connectFlowNodes(graph, 'rule_owner', 'out_done', 'pass');
    assert.equal(w2.ok, true);

    // Incompatible port refused
    const badPort = connectFlowNodes(graph, 'trig_help', 'ai_skill', 'skill');
    assert.equal(badPort.ok, false);

    // Cycle refused
    const cycle = connectFlowNodes(graph, 'rule_owner', 'trig_help', 'record');
    assert.equal(cycle.ok, false);

    // Lepton-style drop-on-wire splice: insert erd_ticket into trig_help -> rule_owner
    const spliced = spliceNodeIntoWire(graph, w1.wire.id, 'erd_ticket');
    assert.equal(spliced.ok, true);
    assert.equal(graph.wires.some(w => w.from === 'trig_help' && w.to === 'erd_ticket'), true);
    assert.equal(graph.wires.some(w => w.from === 'erd_ticket' && w.to === 'rule_owner'), true);
});
