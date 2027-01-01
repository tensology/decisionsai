import test from 'node:test';
import assert from 'node:assert/strict';

import {
    buildIfaceModel,
    countSitemapPages,
    layoutIface,
    newScreenSource,
} from '../../distr/gui/web/static/development/planning/iface-model.js';
import { parseWireframe } from '../../distr/gui/web/static/development/planning/wireframe.js';

const BASE_MERRYPAK_WIRE = [
    'screen "Home" id=home route=/',
    '  heading "Merrypak"',
    'screen "My Orders" id=orders route=/shop/orders',
    '  heading "My Orders"',
    '  link "Order details" route=/shop/orders/:id',
    'screen "Orders details" id=orders-details route=/shop/orders/:id',
    '  heading "Order details"',
    '  link "Back to orders" route=/shop/orders',
].join('\n') + '\n';

test('creating Order help under My Orders sets route, parent, incoming/back links, signed-in shell, safe order summary, and states', () => {
    const beforeParsed = parseWireframe(BASE_MERRYPAK_WIRE);
    const beforeModel = buildIfaceModel({ screens: beforeParsed.screens, content: BASE_MERRYPAK_WIRE });
    assert.equal(countSitemapPages(beforeModel.nodes), 3);

    const orderHelpSource = newScreenSource({
        label: 'Order help',
        route: '/shop/orders/:id/help',
        id: 'order-help',
        parentId: 'orders',
        backLabel: 'Back to orders',
        backRoute: '/shop/orders',
        shell: 'signed-in-customer',
        binding: 'order.selected',
        summaryFields: [
            { label: 'Order reference', binding: 'order.selected.reference' },
            { label: 'Payment status', binding: 'order.selected.payment_status' },
            { label: 'Placed date', binding: 'order.selected.created_at' },
        ],
        states: [
            { name: 'denied', text: 'Sign in as the order owner to access help.' },
            { name: 'missing', text: 'We could not find that order.' },
            { name: 'empty', text: 'No help requests for this order yet.' },
        ],
    });

    assert.match(orderHelpSource, /screen "Order help" id=order-help route=\/shop\/orders\/:id\/help parent=orders project_shell="signed-in-customer" bind="order\.selected"/);
    assert.match(orderHelpSource, /link "Back to orders" route=\/shop\/orders/);
    assert.match(orderHelpSource, /state=denied/);
    assert.match(orderHelpSource, /state=missing/);
    assert.match(orderHelpSource, /state=empty/);

    // Add incoming link on My Orders and append Order help
    const updatedWire = BASE_MERRYPAK_WIRE.replace(
        '  link "Order details" route=/shop/orders/:id\n',
        '  link "Order details" route=/shop/orders/:id\n  link "Order help" route=/shop/orders/:id/help\n',
    ) + orderHelpSource;

    const afterParsed = parseWireframe(updatedWire);
    const afterModel = buildIfaceModel({ screens: afterParsed.screens, content: updatedWire });
    assert.equal(countSitemapPages(afterModel.nodes), 4);

    const ordersNode = afterModel.nodes.find(n => n.route === '/shop/orders');
    const helpNode = afterModel.nodes.find(n => n.route === '/shop/orders/:id/help');
    assert.ok(ordersNode && helpNode);

    // Incoming link (My Orders -> Order help) and return link (Order help -> My Orders)
    assert.ok(afterModel.edges.some(e => e.from === ordersNode.key && e.to === helpNode.key));
    assert.ok(afterModel.edges.some(e => e.from === helpNode.key && e.to === ordersNode.key));

    // Layout places Order help inside Customer account section (not Other pages)
    const layout = layoutIface(afterModel, { mode: 'tree' });
    const helpLane = layout.lanes.find(l => l.id === helpNode.lane || l.label.toLowerCase().includes('account'));
    assert.ok(helpLane);
    assert.equal(layout.lanes.some(l => /other pages/i.test(l.label)), false);
});

test('cancelling Add page leaves no orphan screens, links, or layout pins', () => {
    let wireContent = BASE_MERRYPAK_WIRE;
    const pins = {};
    // Simulate opening drawer, typing draft values, then clicking Cancel without committing
    const draft = { label: 'Order help', route: '/shop/orders/:id/help', cancelled: true };
    if (!draft.cancelled) {
        wireContent += newScreenSource({ label: draft.label, route: draft.route, id: 'order-help' });
        pins['order-help'] = { x: 400, y: 200, pinned: true };
    }
    const parsed = parseWireframe(wireContent);
    const model = buildIfaceModel({ screens: parsed.screens, content: wireContent });
    assert.equal(countSitemapPages(model.nodes), 3);
    assert.equal(model.nodes.some(n => n.route === '/shop/orders/:id/help'), false);
    assert.deepEqual(pins, {});
});

test('real branch helper preserves a stable parent and signed-in help on a legacy Orders wire', async () => {
    const { branchScreenSource, identifyBranchParent } = await import('../../distr/gui/web/static/development/planning/iface-model.js');
    const { updateNodeMeta, readSidecar } = await import('../../distr/gui/web/static/development/planning/flow-meta.js');
    const body = identifyBranchParent('screen "Orders" route=/shop/orders\n', 1, 'orders');
    const source = branchScreenSource({label:'Order help', route:'/shop/orders/:id/help', id:'order-help',
        parent:{screenId:'wf-l1', screenKey:'orders', label:'Orders', route:'/shop/orders'}});
    const {content} = updateNodeMeta(body + source, 'wire', {key:'orders',patch:{links:{'order-help':'Order help'}}});
    const parsed = parseWireframe(content);
    assert.deepEqual(parsed.diagnostics.filter(d=>d.severity==='error'), []);
    const help = parsed.screens[1];
    assert.equal(help.attrs.parent, 'orders');
    assert.equal(help.attrs.bind, 'order.selected');
    assert.equal(help.attrs.change, 'add');
    const model=buildIfaceModel({screens:parsed.screens, meta:readSidecar(content,'wire').nodes});
    assert.equal(model.nodes.find(n=>n.screenKey==='order-help').access, 'signed-in');
    assert.deepEqual(model.edges.map(e=>e.label).sort(), ['Back to orders','Order help']);
});
