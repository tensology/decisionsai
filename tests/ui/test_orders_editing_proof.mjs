import test from 'node:test';
import assert from 'node:assert/strict';

import {
    alignNodes,
    applyNodeProps,
    artboardFor,
    createSceneEditorApi,
    createSceneHistory,
    ensureArtboard,
    moveNodes,
    resizeNode,
    sceneNodeIndex,
    sharedEditImpact,
} from '../../distr/gui/web/static/development/planning/open-pencil-editor.js';

function ordersSceneFixture() {
    return {
        format: 'open-pencil-scene',
        version: '1.0',
        revision: 1,
        document: {
            id: 'doc-orders',
            name: 'My Orders',
            screen_id: 'orders',
            route: '/shop/orders',
            pages: [{
                id: 'page-orders',
                name: 'My Orders',
                frames: [{
                    id: 'frame-orders',
                    name: 'My Orders',
                    type: 'FRAME',
                    x: 0,
                    y: 0,
                    width: 1280,
                    height: 900,
                    children: [
                        {
                            id: 'site-header',
                            name: 'HEADER: Merrypak',
                            type: 'FRAME',
                            sharedComponent: 'SiteHeader',
                            x: 0, y: 0, width: 1280, height: 72,
                            children: [
                                {
                                    id: 'global-search',
                                    name: 'SEARCHBOX: Search products',
                                    type: 'COMPONENT',
                                    componentKind: 'searchbox',
                                    placeholder: 'Search products',
                                    x: 240, y: 14, width: 420, height: 40,
                                },
                            ],
                        },
                        {
                            id: 'orders-search',
                            name: 'SEARCHBOX: Search orders',
                            type: 'COMPONENT',
                            componentKind: 'searchbox',
                            placeholder: 'Search orders',
                            x: 32, y: 144, width: 320, height: 44,
                        },
                        {
                            id: 'orders-col-1',
                            name: 'TH: Reference',
                            type: 'TEXT',
                            characters: 'Reference',
                            x: 32, y: 204, width: 190, height: 36,
                        },
                        {
                            id: 'orders-col-2',
                            name: 'TH: Payment',
                            type: 'TEXT',
                            characters: 'Payment',
                            x: 230, y: 204, width: 190, height: 36,
                        },
                        {
                            id: 'orders-row-1',
                            name: 'DIV: Row 1',
                            type: 'FRAME',
                            x: 32, y: 244, width: 1170, height: 52,
                            children: [
                                {
                                    id: 'order-status-1',
                                    name: 'SPAN: Paid',
                                    type: 'TEXT',
                                    sharedComponent: 'OrderStatusBadge',
                                    characters: 'Paid',
                                    x: 230, y: 256, width: 84, height: 24,
                                },
                            ],
                        },
                    ],
                }],
            }],
        },
    };
}

test('editing orders-search placeholder leaves global-search untouched, supports move/align/resize/nested/phone overrides and undo/redo', () => {
    const history = createSceneHistory(ordersSceneFixture());

    // 1. Change ONLY orders-search placeholder
    history.commit(applyNodeProps(history.scene, ['orders-search'], { placeholder: 'Search by order # or reference' }));
    let idx = sceneNodeIndex(artboardFor(history.scene, 'desktop'));
    assert.equal(idx.byId.get('orders-search').placeholder, 'Search by order # or reference');
    assert.equal(idx.byId.get('global-search').placeholder, 'Search products');

    // 2. Move with snapping & align layers
    history.commit(moveNodes(history.scene, ['orders-search'], 17, 9, { snap: true }));
    history.commit(alignNodes(history.scene, ['orders-search', 'orders-col-1'], 'left'));
    idx = sceneNodeIndex(artboardFor(history.scene, 'desktop'));
    assert.equal(idx.byId.get('orders-search').x, idx.byId.get('orders-col-1').x);

    // 3. Resize a table column
    history.commit(resizeNode(history.scene, 'orders-col-1', { width: 240 }));
    idx = sceneNodeIndex(artboardFor(history.scene, 'desktop'));
    assert.equal(idx.byId.get('orders-col-1').width, 240);

    // 4. Edit nested instance & verify shared-edit impact
    const impact = sharedEditImpact(history.scene, ['order-status-1']);
    assert.equal(impact.shared, true);
    assert.deepEqual(impact.components, ['OrderStatusBadge']);
    assert.match(impact.message, /OrderStatusBadge/);
    const headerChildImpact = sharedEditImpact(history.scene, ['global-search']);
    assert.equal(headerChildImpact.shared, true);
    assert.deepEqual(headerChildImpact.components, ['SiteHeader']);
    history.commit(applyNodeProps(history.scene, ['order-status-1'], { text: 'Paid in full' }));
    idx = sceneNodeIndex(artboardFor(history.scene, 'desktop'));
    assert.equal(idx.byId.get('order-status-1').characters, 'Paid in full');

    // 5. Phone override without mutating desktop width
    history.commit(ensureArtboard(history.scene, 'phone'));
    const phoneFrame = artboardFor(history.scene, 'phone');
    const phoneSearchId = phoneFrame.children.find(c => c.id.startsWith('orders-search')).id;
    history.commit(resizeNode(history.scene, phoneSearchId, { width: 358 }, { device: 'phone' }));
    assert.equal(sceneNodeIndex(artboardFor(history.scene, 'phone')).byId.get(phoneSearchId).width, 360); // snapped to 8px grid
    assert.equal(sceneNodeIndex(artboardFor(history.scene, 'desktop')).byId.get('orders-search').width, 320);

    // 6. Undo & redo preserve exact states
    assert.equal(history.canUndo, true);
    history.undo();
    assert.equal(sceneNodeIndex(artboardFor(history.scene, 'phone')).byId.get(phoneSearchId).width, 320);
    history.redo();
    assert.equal(sceneNodeIndex(artboardFor(history.scene, 'phone')).byId.get(phoneSearchId).width, 360);
});

test('failed save and stale 409 revision rejection preserve unsaved edits and support reload', async () => {
    let serverRevision = 2;
    let savedScene = ordersSceneFixture();
    savedScene.revision = 2;
    let failNext = true;

    const api = createSceneEditorApi({
        workspaceId: 4,
        screenId: 'orders',
        fetchImpl: async (url, init = {}) => {
            if (url.endsWith('/scene-document')) {
                return { ok: true, status: 200, json: async () => ({ revision: serverRevision, digest: 'dig-v2', scene: savedScene, scene_path: 'planning/scenes/orders.pen' }) };
            }
            if (url.endsWith('/scene-save')) {
                if (failNext) {
                    failNext = false;
                    return { ok: false, status: 500, json: async () => ({ detail: 'Disk full' }) };
                }
                const body = JSON.parse(init.body);
                if (body.expected_revision !== serverRevision) {
                    return { ok: false, status: 409, json: async () => ({ detail: 'Stale revision', current_revision: serverRevision }) };
                }
                serverRevision += 1;
                savedScene = { ...body.scene, revision: serverRevision };
                return { ok: true, status: 200, json: async () => ({ revision: serverRevision, digest: 'dig-v3', scene: savedScene }) };
            }
            return { ok: false, status: 404, json: async () => ({ detail: 'Not found' }) };
        },
    });

    const edited = applyNodeProps(ordersSceneFixture(), ['orders-search'], { placeholder: 'Filter orders' });
    // Failed save (500) rejects without mutating local edited scene
    await assert.rejects(() => api.saveScene(edited, 2), /Disk full/);
    assert.equal(sceneNodeIndex(artboardFor(edited)).byId.get('orders-search').placeholder, 'Filter orders');

    // Stale revision (expected 1 vs server 2) rejects with 409 scene-revision-conflict
    await assert.rejects(() => api.saveScene(edited, 1), (err) => err.status === 409 && err.code === 'scene-revision-conflict' && err.current_revision === 2);
    assert.equal(sceneNodeIndex(artboardFor(edited)).byId.get('orders-search').placeholder, 'Filter orders');

    // Valid save advances revision and persists on reload
    const okRes = await api.saveScene(edited, 2);
    assert.equal(okRes.revision, 3);
    assert.equal(okRes.digest, 'dig-v3');
    const reloaded = await api.loadScene();
    assert.equal(reloaded.revision, 3);
    assert.equal(sceneNodeIndex(artboardFor(reloaded.scene)).byId.get('orders-search').placeholder, 'Filter orders');
});

test('measured Orders preserves native phone layout and shares only the order query placeholder', () => {
    const pages = [1280,390].map(viewport=>({viewport,frames:[{id:'root',width:viewport,children:[
        {id:'orders-search',binding:'orders.search_query',placeholder:'Before'},
        {id:'global-search',placeholder:'Products'}
    ]}]}));
    const scene = {document:{renderer:'measured-v1',pages}};
    const next = ensureArtboard(scene,'phone');
    assert.equal(artboardFor(next,'phone').width,390);
    assert.equal(next.document.pages[0].frames.length,1);
    const edited = applyNodeProps(next,['orders-search'],{placeholder:'After'},{device:'phone'});
    for (const page of edited.document.pages) {
        assert.deepEqual(page.frames[0].children.map(n=>n.placeholder),['After','Products']);
    }
    assert.equal(pages[0].frames[0].children[0].placeholder,'Before');
});

test('measured text colour follows the same heading across devices within its role', () => {
    const pages = ['customer','customer','guest'].map((role,i) => ({
        role, viewport:i ? 390 : 1280,
        frames:[{id:'frame', children:[{id:'heading', type:'TEXT', characters:'Orders', color:'#000000'}]}],
    }));
    const scene = {document:{renderer:'measured-v1', pages}};
    const next = applyNodeProps(scene, ['heading'], {fill:'#005c91'}, {device:'phone'});
    assert.deepEqual(next.document.pages.map(p => p.frames[0].children[0].color),
        ['#005c91','#005c91','#000000']);
    assert.equal(pages[0].frames[0].children[0].color, '#000000');
});
