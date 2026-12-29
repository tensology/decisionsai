// Phase 5: Value Systems & Workflow Chaining model (pure, node-testable) + canvas renderer.
// Shares the Lepton-class typed-port, drop-on-wire splicing, and folded-group grammar with Interfaces.

export const VALUE_NODE_KINDS = {
    trigger: { label: 'Page Trigger', inputs: [], outputs: ['event', 'record'] },
    value_rule: { label: 'Value / Rule', inputs: ['event', 'record', 'value'], outputs: ['value', 'pass', 'fail'] },
    transform: { label: 'Transform / Action', inputs: ['event', 'record', 'value', 'text'], outputs: ['record', 'text', 'pass', 'fail'] },
    ai_skill: { label: 'AI + Skill', inputs: ['text', 'record', 'skill'], outputs: ['text', 'record'] },
    data_erd: { label: 'ERD Data', inputs: ['event', 'record', 'value'], outputs: ['record'] },
    outcome: { label: 'Outcome / Route', inputs: ['event', 'record', 'value', 'text', 'pass', 'fail'], outputs: [] },
};

const NODE_ID_RE = /^[A-Za-z][A-Za-z0-9_-]{0,63}$/;

export function createValueFlow(raw = {}) {
    const nodes = [];
    const seen = new Set();
    for (const n of Array.isArray(raw.nodes) ? raw.nodes : []) {
        if (!n || !NODE_ID_RE.test(String(n.id || '')) || seen.has(n.id) || !VALUE_NODE_KINDS[n.kind]) continue;
        seen.add(n.id);
        nodes.push({
            id: n.id,
            kind: n.kind,
            title: String(n.title || VALUE_NODE_KINDS[n.kind].label).trim().slice(0, 80),
            x: Math.round(Number(n.x) || 0),
            y: Math.round(Number(n.y) || 0),
            ...(n.pageKey ? { pageKey: String(n.pageKey) } : {}),
            ...(n.layerId ? { layerId: String(n.layerId) } : {}),
            ...(n.erdTable ? { erdTable: String(n.erdTable) } : {}),
            ...(n.skill ? { skill: String(n.skill) } : {}),
            ...(n.spec ? { spec: String(n.spec).slice(0, 600) } : {}),
        });
    }
    const wires = [];
    const graph = { nodes, wires };
    for (const w of Array.isArray(raw.wires) ? raw.wires : []) {
        connectFlowNodes(graph, w.from, w.to, w.port || 'event');
    }
    return graph;
}

export function canReach(graph, startId, targetId) {
    const stack = [startId];
    const visited = new Set();
    while (stack.length) {
        const cur = stack.pop();
        if (cur === targetId) return true;
        if (visited.has(cur)) continue;
        visited.add(cur);
        for (const w of graph.wires) {
            if (w.from === cur) stack.push(w.to);
        }
    }
    return false;
}

export function connectFlowNodes(graph, fromId, toId, port = 'event') {
    if (!graph || !fromId || !toId || fromId === toId) return { ok: false, reason: 'invalid_endpoints' };
    const from = graph.nodes.find((n) => n.id === fromId);
    const to = graph.nodes.find((n) => n.id === toId);
    if (!from || !to) return { ok: false, reason: 'missing_node' };
    const fromSpec = VALUE_NODE_KINDS[from.kind];
    const toSpec = VALUE_NODE_KINDS[to.kind];
    if (!fromSpec.outputs.includes(port) || !toSpec.inputs.includes(port)) {
        return { ok: false, reason: 'incompatible_port' };
    }
    if (graph.wires.some((w) => w.from === fromId && w.to === toId && w.port === port)) {
        return { ok: false, reason: 'duplicate_wire' };
    }
    if (canReach(graph, toId, fromId)) {
        return { ok: false, reason: 'cycle_refused' };
    }
    const wire = { id: `w_${fromId}_${toId}_${port}`, from: fromId, to: toId, port };
    graph.wires.push(wire);
    return { ok: true, wire };
}

/**
 * Lepton-style drop-on-wire splicing: insert `midNodeId` directly into an existing wire.
 */
export function spliceNodeIntoWire(graph, wireId, midNodeId) {
    const idx = graph.wires.findIndex((w) => w.id === wireId);
    if (idx < 0) return { ok: false, reason: 'wire_not_found' };
    const orig = graph.wires[idx];
    const mid = graph.nodes.find((n) => n.id === midNodeId);
    if (!mid || mid.id === orig.from || mid.id === orig.to) return { ok: false, reason: 'invalid_mid_node' };
    const midSpec = VALUE_NODE_KINDS[mid.kind];
    if (!midSpec.inputs.includes(orig.port) || !midSpec.outputs.includes(orig.port)) {
        return { ok: false, reason: 'incompatible_port' };
    }
    graph.wires.splice(idx, 1);
    const first = connectFlowNodes(graph, orig.from, mid.id, orig.port);
    const second = connectFlowNodes(graph, mid.id, orig.to, orig.port);
    if (!first.ok || !second.ok) {
        graph.wires.splice(idx, 0, orig);
        return { ok: false, reason: 'splice_failed' };
    }
    return { ok: true, wires: [first.wire, second.wire] };
}
