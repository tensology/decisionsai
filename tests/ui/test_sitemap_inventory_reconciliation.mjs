import test from 'node:test';
import assert from 'node:assert/strict';
import { parseWireframe } from '../../distr/gui/web/static/development/planning/wireframe.js';
import { buildIfaceModel, countSitemapPages, mergeRouteAliases } from '../../distr/gui/web/static/development/planning/iface-model.js';
import { buildSitemapTree, layoutSitemapTree } from '../../distr/gui/web/static/development/planning/sitemap-tree-layout.js';

test('inventory reconciliation excludes flow maps, base templates, and utility endpoints from page counts', () => {
    const wire = [
        'screen "Overview · Merrypak" id=overview route="/"',
        '  heading "Overview"',
        'screen "Flow map · Merrypak" id=flow-map',
        '  heading "Flow map"',
        'screen "Base template · Merrypak" id=base-tpl',
        '  heading "Base template"',
        'screen "Home" id=home route="/"',
        '  link "Orders" route="/shop/orders"',
        'screen "Orders" id=orders route="/shop/orders"',
        '  heading "Orders"',
        'screen "Logout" id=logout route="/logout"',
        '  heading "Logout"',
    ].join('\n');

    const doc = parseWireframe(wire);
    const model = buildIfaceModel({ screens: doc.screens, source: wire });
    assert.equal(model.inventory.rawScreens, 6);
    assert.equal(model.inventory.pageCount, 2); // Home + Orders
    assert.equal(model.inventory.endpointCount, 1); // Logout
    assert.equal(model.inventory.guidanceCount, 0);
    assert.equal(
        model.inventory.canvasObjects,
        model.inventory.pageCount + model.inventory.endpointCount + model.inventory.guidanceCount,
    );
    assert.equal(model.inventory.hiddenByReason['journey map'], 1);
    assert.equal(model.inventory.hiddenByReason['flow map'], 1);
    assert.equal(model.inventory.hiddenByReason['base template'], 1);
    assert.equal(countSitemapPages(model.nodes), 2);
});

test('mergeRouteAliases merges duplicate canonical routes while preserving notes and inbound links', () => {
    const nodes = [
        { key: 'w:home', label: 'Home', route: '/', lane: 'public', kind: 'page' },
        { key: 's:orders', sitemapId: 'orders', label: 'Orders', route: '/shop/orders', lane: 'app', kind: 'page', note: 'Primary note' },
        { key: 'w:orders-dup', label: 'Orders (alias)', route: '/shop/orders/', lane: 'app', kind: 'page', note: 'Alias note' },
    ];
    const edges = [
        { from: 'w:home', to: 'w:orders-dup', kind: 'link', label: 'My Orders' },
    ];
    const res = mergeRouteAliases(nodes, edges);
    assert.equal(res.nodes.length, 2);
    assert.equal(res.mergedAliases.length, 1);
    assert.equal(res.mergedAliases[0].route, '/shop/orders');
    const canonical = res.nodes.find((n) => n.key === 's:orders');
    assert.ok(canonical.note.includes('Primary note'));
    assert.ok(canonical.note.includes('Alias note'));
    assert.equal(res.edges.length, 1);
    assert.equal(res.edges[0].from, 'w:home');
    assert.equal(res.edges[0].to, 's:orders');
});

test('default sitemap view builds named sections left to right with commerce/account hierarchies and distinct admin', () => {
    const wire = [
        'screen "Home" id=home route="/"',
        '  heading "Home"',
        'screen "Category" id=category route="/category/:ids/*"',
        '  heading "Category"',
        'screen "Catalogue details" id=product route="/catalogue/:sku"',
        '  heading "Product"',
        'screen "Basket" id=basket route="/shop/basket"',
        '  heading "Basket"',
        'screen "Checkout" id=checkout route="/shop/checkout"',
        '  heading "Checkout"',
        'screen "Profile" id=profile route="/account/profile"',
        '  heading "Profile"',
        'screen "Orders" id=orders route="/shop/orders"',
        '  heading "Orders"',
        'screen "Orders details" id=order-detail route="/shop/orders/:id"',
        '  heading "Order Detail"',
        'screen "Admin: Customer" id=admin-customer route="/admin/backend/customer"',
        '  heading "Customers"',
    ].join('\n');

    const doc = parseWireframe(wire);
    const model = buildIfaceModel({ screens: doc.screens, source: wire });
    const tree = buildSitemapTree(model);
    const layout = layoutSitemapTree(model, { direction: 'right' });

    const labels = layout.lanes.map((l) => l.label);
    assert.deepEqual(labels, ['Home', 'Catalogue', 'Shopping', 'Customer account', 'Administration']);
    assert.ok(!labels.includes('Other pages'));
    // Left-to-right monotonic x order
    for (let i = 1; i < layout.lanes.length; i += 1) {
        assert.ok(layout.lanes[i].x > layout.lanes[i - 1].x, `Expected ${labels[i]} to be right of ${labels[i - 1]}`);
    }
    const childrenOf = (route) => {
        const node = model.nodes.find((n) => n.route === route);
        return (tree.childrenMap.get(node.key) || []).map((k) => model.byKey.get(k)?.route);
    };
    assert.ok(childrenOf('/category/:ids/*').includes('/catalogue/:sku'));
    assert.ok(childrenOf('/shop/basket').includes('/shop/checkout'));
    assert.ok(childrenOf('/account/profile').includes('/shop/orders'));
    assert.ok(childrenOf('/shop/orders').includes('/shop/orders/:id'));
    // Top-level non-Home, non-Admin entries explain their unresolved parent
    const basket = model.nodes.find((n) => n.route === '/shop/basket');
    assert.ok(basket.unresolvedParentReason);
});

test('tree sections enclose deep descendants and keep independent widths in the canvas', async () => {
    const { layoutIface } = await import('../../distr/gui/web/static/development/planning/iface-model.js');
    const source = ['/', '/shop/basket', '/shop/checkout', '/shop/checkout/gateway',
        '/shop/checkout/gateway/success', '/shop/checkout/gateway/failed', '/shop/checkout/confirm/:id',
        '/account/profile', '/shop/orders'].map((route, i) =>
        `screen "Page ${i}" id=p${i} route="${route}"\n  heading "Page ${i}"`).join('\n');
    const model = buildIfaceModel({ screens: parseWireframe(source).screens, source });
    const layout = layoutIface(model);
    assert.equal(layout.focus, 'tree');
    for (const node of model.nodes) {
        const matches = layout.lanes.filter(l => l.x <= node.x && l.y + 34 <= node.y &&
            l.x + l.w >= node.x + node.w && l.y + l.h >= node.y + node.h);
        assert.equal(matches.length, 1, node.route);
    }
});

test('dynamic samples require a matching screen and cannot inherit another page', async () => {
    const { captureFor } = await import('../../distr/gui/web/static/development/planning/iface-model.js');
    const list = { route: '/shop/orders', image: 'list' };
    const sample = { route: '/shop/orders/ORD-1', image: 'one' };
    const captures = { byRoute: { '/shop/orders': list }, pages: { detail: sample, old: list } };
    const node = { route: '/shop/orders/:id' };
    assert.equal(captureFor(captures, node, 'missing'), null);
    assert.equal(captureFor(captures, node, 'old'), null);
    assert.equal(captureFor(captures, node, 'detail'), sample);
    assert.equal(captureFor(captures, { route: '/shop/orders/:id/help' }, 'detail'), null);
});

test('a saved pin displaces the automatic card into the vacated section slot on reload', async () => {
    const { layoutIface } = await import('../../distr/gui/web/static/development/planning/iface-model.js');
    const source = ['/', '/shop/basket', '/shop/checkout', '/shop/checkout/gateway',
        '/shop/checkout/gateway/failed', '/gift-vouchers'].map((route, i) =>
        `screen "Page ${i}" id=p${i} route="${route}"\n  heading "Page ${i}"`).join('\n');
    const build = () => buildIfaceModel({ screens: parseWireframe(source).screens, source });
    const baseline = build();
    layoutIface(baseline);
    const position = (model, key) => {
        const { x, y } = model.nodes.find(n => n.screenKey === key);
        return { x, y };
    };
    const pinned = { p4: position(baseline, 'p5') };
    const model = build();
    layoutIface(model, { pinned });
    assert.deepEqual(position(model, 'p4'), pinned.p4);
    assert.deepEqual(position(model, 'p5'), position(baseline, 'p4'));
});
