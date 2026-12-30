import { register } from 'node:module';
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';

register(new URL('./strip-query-loader.mjs', import.meta.url).href);

const { classifyFlowEdge, flowEdgeLabel, FLOW_LABELS_PUBLIC, FLOW_TYPES } = await import('../../distr/gui/web/static/development/planning/iface-canvas.js');
const { connectedSitemap } = await import('../../distr/gui/web/static/development/planning/sitemap.js');
const { buildIfaceModel } = await import('../../distr/gui/web/static/development/planning/iface-model.js');

test('Phase 5: classifier identifies all six edge kinds including POST form labels', () => {
    assert.deepEqual(FLOW_TYPES, ['navigation', 'form', 'redirect', 'auth', 'success', 'failure']);
    assert.equal(classifyFlowEdge({ kind: 'navigation', label: 'About' }), 'navigation');
    assert.equal(classifyFlowEdge({ kind: 'form', label: 'POST Sign in' }), 'form');
    assert.equal(classifyFlowEdge({ kind: 'link', label: 'POST Sign in' }), 'form');
    assert.equal(classifyFlowEdge({ kind: 'redirect', label: 'HTTP 302' }), 'redirect');
    assert.equal(classifyFlowEdge({ kind: 'auth', label: 'authentication boundary' }), 'auth');
    assert.equal(classifyFlowEdge({ kind: 'gate', label: '302 sign-in required' }), 'auth');
    assert.equal(classifyFlowEdge({ kind: 'success', label: '/home' }), 'success');
    assert.equal(classifyFlowEdge({ kind: 'failure', label: '/login' }), 'failure');
    assert.equal(classifyFlowEdge({ kind: 'parent', label: 'navigation hierarchy' }), '');
    assert.equal(classifyFlowEdge({ kind: 'journey', label: 'Next' }), 'navigation');
});

test('Phase 5: labels stay short and preserve form submit text', () => {
    assert.equal(flowEdgeLabel({ kind: 'form', label: 'POST Sign in' }), 'POST Sign in');
    assert.equal(flowEdgeLabel({ kind: 'success', label: '/dashboard' }), 'success · /dashboard');
    assert.equal(flowEdgeLabel({ kind: 'failure', label: '' }), 'failure');
    assert.equal(flowEdgeLabel({ kind: 'auth', label: '302 sign-in required' }), 'auth gate · 302 sign-in required');
    assert.ok(FLOW_LABELS_PUBLIC.form && FLOW_LABELS_PUBLIC.success && FLOW_LABELS_PUBLIC.failure);
});

test('Phase 5: connected sitemap and iface model retain typed flow edges', () => {
    const sitemap = {
        nodes: [
            { id: 'home', kind: 'page', label: 'Home', route: '/', status: 'verified' },
            { id: 'login', kind: 'page', label: 'Sign in', route: '/login', status: 'verified' },
            { id: 'dash', kind: 'page', label: 'Dashboard', route: '/dashboard', status: 'verified' },
            { id: 'old', kind: 'page', label: 'Old', route: '/old', status: 'verified' },
            { id: 'private', kind: 'page', label: 'Private', route: '/private', status: 'verified' },
        ],
        edges: [
            { from: 'home', to: 'dash', kind: 'navigation', label: 'Open dashboard' },
            { from: 'login', to: 'dash', kind: 'form', label: 'POST Sign in' },
            { from: 'old', to: 'dash', kind: 'redirect', label: 'HTTP 302' },
            { from: 'private', to: 'login', kind: 'auth', label: '302 sign-in required' },
            { from: 'dash', to: 'home', kind: 'success', label: '/home' },
            { from: 'dash', to: 'login', kind: 'failure', label: '/login' },
        ],
        scaffolding: [],
    };
    const graph = connectedSitemap(sitemap, []);
    assert.deepEqual(graph.edges.map(e => e.kind), ['navigation', 'form', 'redirect', 'auth', 'success', 'failure']);
    const model = buildIfaceModel({ sitemap, screens: [] });
    const kinds = new Set(model.edges.map(e => e.kind));
    for (const kind of FLOW_TYPES) assert.equal(kinds.has(kind), true, `missing ${kind}`);
    const form = model.edges.find(e => e.kind === 'form');
    assert.equal(form.label, 'POST Sign in');
    assert.equal(classifyFlowEdge(form), 'form');
});

test('Phase 5: canvas and CSS render six typed markers, halo, zoom and menu filtering', async () => {
    const js = await readFile(new URL('../../distr/gui/web/static/development/planning/iface-canvas.js', import.meta.url), 'utf8');
    const css = await readFile(new URL('../../distr/gui/web/static/development/planning/styles.css', import.meta.url), 'utf8');
    assert.match(js, /FLOW_TYPES\.map\(\(t\) => .*iface-arrow-\$\{t\}/);
    assert.match(js, /data-flow="\$\{flow\}"/);
    assert.match(js, /iface-edge-type/);
    assert.match(js, /placeEdgeLabels/);
    for (const kind of FLOW_TYPES) {
        assert.match(css, new RegExp(`\\.iface-edge\\[data-flow="${kind}"\\]`), `CSS style for ${kind}`);
        assert.match(css, new RegExp(`marker\\.iface-arrow-${kind} path`), `marker style for ${kind}`);
    }
    assert.match(css, /paint-order: stroke/);
    assert.match(css, /--iface-zoom/);
    assert.match(css, /selected-links-only \.iface-edge\[data-flow\]:not\(\[data-menu="yes"\]\)/);
    assert.match(css, /\.iface-edge\[data-menu="yes"\] \{ visibility: hidden/);
    assert.match(css, /\.iface-edge:not\(\[data-kind="parent"\]\):not\(\[data-flow\]\) \{ visibility: hidden/, 'show-all state keeps non-menu flow arrows visible');
    assert.match(css, /:not\(\.selected-links-only\) \.iface-edge\[data-menu="yes"\] \{ visibility: visible/);
});

test('Phase 5: hierarchy parent edges never overwrite typed flow edges', () => {
    const sitemap = {
        nodes: [
            { id: 'home', kind: 'page', label: 'Home', route: '/', status: 'verified' },
            { id: 'login', kind: 'page', label: 'Sign in', route: '/login', status: 'verified' },
            { id: 'dash', kind: 'page', label: 'Dashboard', route: '/dashboard', status: 'verified' },
        ],
        edges: [
            { from: 'login', to: 'dash', kind: 'form', label: 'POST Sign in' },
            { from: 'home', to: 'dash', kind: 'form', label: 'POST Open' },
            { from: 'home', to: 'dash', kind: 'parent', label: 'navigation hierarchy' },
        ],
        scaffolding: [],
    };
    const nodeKey = (model, route) => model.nodes.find(n => n.route === route)?.key;
    const model = buildIfaceModel({ sitemap, screens: [] });
    const loginKey = nodeKey(model, '/login');
    const homeKey = nodeKey(model, '/');
    const form = model.edges.find(e => e.from === loginKey);
    assert.equal(form?.kind, 'form');
    assert.equal(form?.label, 'POST Sign in');
    const homeEdge = model.edges.find(e => e.from === homeKey);
    assert.equal(homeEdge?.kind, 'form');
    assert.equal(model.edges.some(e => e.kind === 'parent' && e.from === homeKey && e.to === homeEdge?.to), false);

    const parentFirst = buildIfaceModel({
        sitemap: { ...sitemap, edges: [
            { from: 'home', to: 'dash', kind: 'parent', label: 'navigation hierarchy' },
            { from: 'home', to: 'dash', kind: 'form', label: 'POST Open' },
        ] },
        screens: [],
    });
    const pKey = nodeKey(parentFirst, '/');
    assert.equal(parentFirst.edges.find(e => e.from === pKey)?.kind, 'form');
});

test('Phase 5: sitemap tab legend and styles include form edges', async () => {
    const js = await readFile(new URL('../../distr/gui/web/static/development/planning/conversation.js', import.meta.url), 'utf8');
    const css = await readFile(new URL('../../distr/gui/web/static/development/planning/styles.css', import.meta.url), 'utf8');
    assert.match(js, /'parent', 'navigation', 'form'/);
    assert.match(css, /\.plan-sitemap-edge-form\s*\{[^}]*stroke:/);
    assert.match(css, /\.plan-sitemap-legend span\[data-kind="form"\]::before/);
});
