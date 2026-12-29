import { register } from 'node:module';
import test from 'node:test';
import assert from 'node:assert/strict';

register(new URL('./strip-query-loader.mjs', import.meta.url).href);

const { buildIfaceModel, layoutIface } = await import('../../distr/gui/web/static/development/planning/iface-model.js');
const { buildSitemapTree, findSpatialNeighbor, layoutSitemapTree } = await import('../../distr/gui/web/static/development/planning/sitemap-tree-layout.js');
const { atPlaybackEnd, computeSceneSpans, computeHyperframeStepSlices, frameTimecode } = await import('../../distr/gui/web/static/development/planning/shot-timeline.js');
const { readSidecar, writeSidecar, updateNodeMeta, updateFramesMeta, updatePortalsMeta, renameNodeId, cleanFrames, cleanPortals } = await import('../../distr/gui/web/static/development/planning/flow-meta.js');

const screen = (id, label, route, children = []) => ({ id, label, attrs: { id, route }, children });

test('layoutSitemapTree builds non-overlapping right, left, and balanced layouts and breaks cycles', () => {
    const model = buildIfaceModel({
        screens: [
            screen('home', 'Home', '/', [
                { type: 'link', label: 'Shop', attrs: { route: '/shop' }, children: [] },
                { type: 'link', label: 'Account', attrs: { route: '/account' }, children: [] },
            ]),
            screen('shop', 'Shop', '/shop', [
                { type: 'link', label: 'Product', attrs: { route: '/shop/item' }, children: [] },
                { type: 'link', label: 'Back Home', attrs: { route: '/' }, children: [] },
            ]),
            screen('item', 'Product', '/shop/item'),
            screen('account', 'Account', '/account'),
        ],
    });

    const tree = buildSitemapTree(model);
    assert.ok(tree.connected.length >= 1);

    const right = layoutSitemapTree(model, { direction: 'right' });
    assert.equal(right.focus, 'tree');
    const home = model.nodes.find(n => n.screenKey === 'home');
    const shop = model.nodes.find(n => n.screenKey === 'shop');
    const item = model.nodes.find(n => n.screenKey === 'item');
    assert.ok(home.x < shop.x && shop.x < item.x, 'right tree expands left-to-right');

    const left = layoutSitemapTree(model, { direction: 'left' });
    assert.equal(left.focus, 'tree');
    assert.ok(home.x > shop.x && shop.x > item.x, 'left tree expands right-to-left');

    const balanced = layoutIface(model, { mode: 'tree', treeDirection: 'balance' });
    assert.equal(balanced.focus, 'tree');
    assert.ok(balanced.width > 0 && balanced.height > 0);
});

test('layoutSitemapTree collapses subtrees and reports hidden keys and descendant counts', () => {
    const model = buildIfaceModel({
        screens: [
            screen('home', 'Home', '/'),
            screen('shop', 'Shop', '/shop'),
            screen('cart', 'Cart', '/shop/cart'),
            screen('checkout', 'Checkout', '/shop/cart/checkout'),
        ],
    });
    const shopNode = model.nodes.find(n => n.screenKey === 'shop');
    const res = layoutIface(model, { mode: 'tree', collapsed: new Set([shopNode.key]) });
    assert.equal(res.collapsedCounts.get(shopNode.key), 2);
    assert.equal(res.hiddenKeys.size, 2);
    for (const k of res.hiddenKeys) {
        const node = model.byKey.get(k);
        assert.ok(node.route.startsWith('/shop/'));
    }
});

test('flow-meta.js preserves frames across read, write, updateNodeMeta, and renameNodeId', () => {
    const wire = [
        'screen "Home" id=home route=/',
        '  heading "Welcome"',
        'screen "Shop" id=shop route=/shop',
        '  heading "Shop"',
    ].join('\n');

    const frames = [
        { id: 'flow-1', title: 'Public Journey', x: 10, y: 20, w: 500, h: 320, color: 'orange', order: 0 },
        { id: 'bad', title: 'Too small', x: 0, y: 0, w: 10, h: 10 },
    ];
    assert.equal(cleanFrames(frames).length, 1);

    const withFrames = updateFramesMeta(wire, 'wire', frames);
    const parsed = readSidecar(withFrames, 'wire');
    assert.equal(parsed.frames.length, 1);
    assert.equal(parsed.frames[0].title, 'Public Journey');
    assert.equal(parsed.frames[0].color, 'orange');

    const afterNodeEdit = updateNodeMeta(withFrames, 'wire', { key: 'home', patch: { note: 'Landing page' } });
    const parsedAfterNode = readSidecar(afterNodeEdit.content, 'wire');
    assert.equal(parsedAfterNode.nodes.home.note, 'Landing page');
    assert.equal(parsedAfterNode.frames.length, 1);
    assert.equal(parsedAfterNode.frames[0].id, 'flow-1');

    const renamed = renameNodeId(afterNodeEdit.content, 'wire', 'home', 'landing');
    const parsedAfterRename = readSidecar(renamed.content, 'wire');
    assert.equal(parsedAfterRename.nodes.landing.note, 'Landing page');
    assert.equal(parsedAfterRename.frames.length, 1);

    const cleared = writeSidecar(renamed.content, 'wire', {}, []);
    assert.equal(readSidecar(cleared, 'wire').frames.length, 0);
});

test('findSpatialNeighbor resolves closest aligned neighbors in all four directions', () => {
    const nodes = [
        { key: 'center', x: 300, y: 300, w: 200, h: 140 },
        { key: 'right-aligned', x: 600, y: 300, w: 200, h: 140 },
        { key: 'right-far', x: 600, y: 550, w: 200, h: 140 },
        { key: 'left', x: 20, y: 310, w: 200, h: 140 },
        { key: 'up', x: 305, y: 60, w: 200, h: 140 },
        { key: 'down', x: 295, y: 520, w: 200, h: 140 },
    ];
    assert.equal(findSpatialNeighbor(nodes[0], nodes, 'ArrowRight')?.key, 'right-aligned');
    assert.equal(findSpatialNeighbor(nodes[0], nodes, 'ArrowLeft')?.key, 'left');
    assert.equal(findSpatialNeighbor(nodes[0], nodes, 'ArrowUp')?.key, 'up');
    assert.equal(findSpatialNeighbor(nodes[0], nodes, 'ArrowDown')?.key, 'down');
    assert.equal(findSpatialNeighbor(nodes[3], nodes, 'ArrowLeft'), null);
});

test('computeSceneSpans matches clips by coordinate containment and shotKeys and rolls up durations', () => {
    const clips = [
        { start: 0, end: 2.5, duration: 2.5, node: { key: 'shot_1', x: 100, y: 100, w: 200, h: 140 } },
        { start: 2.5, end: 5.0, duration: 2.5, node: { key: 'shot_2', x: 340, y: 100, w: 200, h: 140 } },
        { start: 5.0, end: 9.5, duration: 4.5, node: { key: 'shot_3', screenKey: 'shot_3', x: 620, y: 100, w: 200, h: 140 } },
    ];
    const frames = [
        { id: 'scene-2', title: 'Act 2 · Payoff', x: 900, y: 900, w: 200, h: 180, color: 'blue', order: 1, shotKeys: ['shot_3'] },
        { id: 'scene-1', title: 'Act 1 · Opening', x: 80, y: 60, w: 500, h: 220, color: 'orange', order: 0 },
    ];
    const spans = computeSceneSpans(frames, clips);
    assert.equal(spans.length, 2);
    assert.equal(spans[0].id, 'scene-1');
    assert.equal(spans[0].start, 0);
    assert.equal(spans[0].end, 5.0);
    assert.equal(spans[0].duration, 5.0);
    assert.equal(spans[0].clipCount, 2);
    assert.equal(spans[0].firstClipIndex, 0);

    assert.equal(spans[1].id, 'scene-2');
    assert.equal(spans[1].start, 5.0);
    assert.equal(spans[1].end, 9.5);
    assert.equal(spans[1].duration, 4.5);
    assert.equal(spans[1].firstClipIndex, 2);
});

test('frameTimecode formats default 30fps and explicit 25fps tutorial timecodes', () => {
    assert.equal(frameTimecode(0), '00:00:00');
    assert.equal(frameTimecode(920.76), '15:20:23');
    assert.equal(frameTimecode(920.76, 25), '15:20:19');
    assert.equal(frameTimecode(7.04, 25), '00:07:01');
});

test('computeHyperframeStepSlices computes full and trimmed step segments cleanly', () => {
    const layer = {
        id: 'guide01',
        kind: 'hyperframe',
        start: 10,
        steps: [
            [0.0, 'Intro', 'First card'],
            [3.92, 'Download', 'Visit site'],
            [7.04, 'Install', 'Run script'],
        ],
    };
    const full = computeHyperframeStepSlices(layer, 10);
    assert.equal(full.length, 3);
    assert.equal(full[0].title, 'Intro');
    assert.equal(full[0].absStart, 10);
    assert.equal(full[0].absEnd, 13.92);
    assert.equal(Math.round(full[0].leftPct * 100) / 100, 0);
    assert.equal(Math.round(full[0].widthPct * 100) / 100, 39.2);
    assert.equal(full[2].absStart, 17.04);
    assert.equal(full[2].absEnd, 20);

    const trimmed = computeHyperframeStepSlices({ ...layer, start: 5, in_offset: 5 }, 2);
    assert.equal(trimmed.length, 1);
    assert.equal(trimmed[0].title, 'Download');
    assert.equal(trimmed[0].absStart, 5);
    assert.equal(trimmed[0].absEnd, 7);
    assert.equal(trimmed[0].leftPct, 0);
    assert.equal(trimmed[0].widthPct, 100);

    assert.deepEqual(computeHyperframeStepSlices({ id: 'empty' }, 5), []);
});

test('Cutroom replays from a rounded end without swallowing the previous frame or a longer soundtrack', () => {
    for (const fps of [24, 25, 30, 60]) {
        const end = 10.08;
        const snapped = Math.round(end * fps) / fps;
        assert.equal(atPlaybackEnd(snapped, end, fps), true);
        assert.equal(atPlaybackEnd(end, end, fps), true);
        assert.equal(atPlaybackEnd(snapped - 1 / fps, end, fps), false);
        assert.equal(atPlaybackEnd(snapped, 12, fps), false);
    }
});

test('journey overlay preserves conditional and in-page evidence independently of review', () => {
    const model = buildIfaceModel({
        screens: [screen('basket','Basket','/basket'), screen('checkout','Checkout','/checkout')],
        journeys: {matrix: [
            {id:'empty',origin:'/checkout',destination:'/basket',kind:'redirect',action:'open',
             observed:'/basket',evidence:'a',result:'verified',precondition:'empty'},
            {id:'invalid',origin:'/checkout',destination:'/checkout',kind:'form',action:'submit',
             observed:'/checkout',evidence:'b',result:'verified'},
            {id:'missing',origin:'/basket',destination:'/checkout',kind:'action',result:'failed'}
        ]}, reviews: {missing:'confirmed'}
    });
    assert.equal(model.relationships.length,3);
    assert.equal(model.relationships[2].verified,false);
    assert.equal(model.edges.filter(e => e.verified).length,1);
    assert.equal(model.edges.find(e => e.verified).precondition,'empty');
});

test('reviewed outlines stay on their exact routes and missing outlines stay explicit', () => {
    const outlines = {'/shop': {status:'verified', scene:'a'.repeat(64), src:'/preview'}, '/account':{status:'missing'}};
    const model = buildIfaceModel({
        screens:[screen('shop','Shop','/shop'),screen('account','Account','/account'),screen('item','Item','/shop/item')],
        captures:{pages:{}, outlines}, includeOrphans:true
    });
    assert.deepEqual(model.nodes.find(n=>n.route==='/shop').outline, outlines['/shop']);
    assert.equal(model.nodes.find(n=>n.route==='/account').outline.status, 'missing');
    assert.equal(model.nodes.find(n=>n.route==='/shop/item').outline.status, 'missing');
});

test('overview assigns one primary branch per template and indexes shared URLs', async () => {
    const { sitemapIndex } = await import('../../distr/gui/web/static/development/planning/sitemap-tree-layout.js');
    const routes = ['/shop/orders','/shop/checkout','/catalogue/:sku','/admin','/login','/','/support/faq'];
    const pages = routes.map((route,i)=>({id:String(i),route,aliases:i===2?['/product/:sku']:[]}));
    const before = JSON.stringify(pages);
    const map = sitemapIndex({pages});
    assert.equal(map.groups.length,7);
    assert.equal(map.groups.flatMap(g=>g.pages).length,7);
    assert.equal(map.byId.get('0').branch,'Customer account');
    assert.equal(map.byId.get('1').branch,'Shopping');
    assert.equal(map.byId.get('2').label,'Product detail');
    assert.ok(map.byId.get('2').terms.includes('/product/:sku'));
    assert.equal(JSON.stringify(pages),before);
});

test('mapped boards exclude legacy, redirected, failed and stale page captures', async () => {
    const { pageCaptureFor } = await import('../../distr/gui/web/static/development/planning/page-captures.js');
    const shot = { image: '/orders.png', route: '/shop/orders' };
    const health = { status_code: 200, redirected_to_login: false };
    const ws = { interface_shots: { orders: shot } };
    assert.ok(pageCaptureFor(ws).pages.orders);
    ws.has_site_map = true;
    for (const fields of [{}, { health: {} }, { health: { ...health, redirected_to_login: true } },
        { health: { ...health, status_code: 404 } }, { health, current: false }]) {
        ws.interface_shots.orders = { ...shot, ...fields };
        assert.equal(pageCaptureFor(ws), null);
    }
    ws.interface_shots.orders = { ...shot, health };
    assert.equal(pageCaptureFor(ws).byRoute[shot.route].full, shot.image);
});

test('Phase 2: Home roots public branches, Administration roots separately, and competing parents are flagged', () => {
    const model = buildIfaceModel({
        screens: [
            screen('home', 'Home', '/', [
                { type: 'link', label: 'Shop', attrs: { route: '/shop' }, children: [] },
                { type: 'link', label: 'Account', attrs: { route: '/account' }, children: [] },
                { type: 'link', label: 'Admin', attrs: { route: '/admin' }, children: [] },
            ]),
            screen('shop', 'Shop', '/shop', [
                { type: 'link', label: 'Orders', attrs: { route: '/shop/orders' }, children: [] },
            ]),
            screen('account', 'Account', '/account', [
                { type: 'link', label: 'Orders', attrs: { route: '/shop/orders' }, children: [] },
            ]),
            screen('orders', 'My Orders', '/shop/orders'),
            screen('admin', 'Admin', '/admin', [
                { type: 'link', label: 'Staff Orders', attrs: { route: '/admin/orders' }, children: [] },
            ]),
            screen('admin_orders', 'Staff Orders', '/admin/orders'),
        ],
    });
    const tree = buildSitemapTree(model);
    assert.equal(tree.forest[0].node.route, '/', 'Home is the primary root');
    const adminRoot = tree.forest.find(t => t.node.route === '/admin');
    assert.ok(adminRoot, 'Administration roots separately from Home');
    assert.equal(adminRoot.children.length, 1);
    const ordersNode = model.nodes.find(n => n.route === '/shop/orders');
    assert.ok(Array.isArray(ordersNode.competingParents) && ordersNode.competingParents.length >= 1, 'competing parents recorded');
    const autoLayout = layoutIface(model, { mode: 'auto' });
    assert.equal(autoLayout.focus, 'tree', 'auto layout selects rooted branch tree for >= 6 pages with Home');
});

test('Phase 2: flow-meta.js persists collapsed frames and wireless portals and refuses self-cycles', () => {
    const wire = [
        'screen "Home" id=home route=/',
        '  heading "Home"',
        'screen "Support" id=support route=/support',
        '  heading "Support"',
    ].join('\n');
    const frames = [
        { id: 'grp-1', title: 'Customer Account', x: 40, y: 80, w: 420, h: 260, color: 'blue', collapsed: true, order: 0 },
    ];
    const portals = [
        { id: 'p-support', name: 'Help Portal', color: 'green', fromKey: 'home', toKey: 'support' },
        { id: 'p-bad', name: 'Self Loop', fromKey: 'home', toKey: 'home' },
    ];
    assert.equal(cleanPortals(portals).length, 1, 'self-cycle portal refused');
    const withFrames = updateFramesMeta(wire, 'wire', frames);
    const withBoth = updatePortalsMeta(withFrames, 'wire', portals);
    const parsed = readSidecar(withBoth, 'wire');
    assert.equal(parsed.frames[0].collapsed, true);
    assert.equal(parsed.portals.length, 1);
    assert.equal(parsed.portals[0].toKey, 'support');

    const renamed = renameNodeId(withBoth, 'wire', 'support', 'help');
    const parsedAfterRename = readSidecar(renamed.content, 'wire');
    assert.equal(parsedAfterRename.portals[0].toKey, 'help');
    assert.equal(parsedAfterRename.frames[0].collapsed, true);
});
