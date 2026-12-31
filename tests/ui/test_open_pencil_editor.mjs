import { register } from 'node:module';
import test from 'node:test';
import assert from 'node:assert/strict';

register(new URL('./strip-query-loader.mjs', import.meta.url).href);

const {
    SNAP_GRID,
    addNodeToFrame,
    alignNodes,
    applyNodeProps,
    artboardFor,
    createSceneEditorApi,
    createSceneHistory,
    deleteNodes,
    ensureArtboard,
    groupNodes,
    moveNodes,
    resizeNode,
    rootFrame,
    sceneNodeIndex,
    selectNode,
    snapRectToSiblings,
    snapValue,
} = await import('../../distr/gui/web/static/development/planning/open-pencil-editor.js');
const { applySceneText } = await import('../../distr/gui/web/static/development/planning/inline-edit/scene-inline.js');

function sampleScene() {
    return {
        revision: 1,
        document: {
            name: 'MerryPak',
            pages: [{
                id: 'page-1',
                name: 'Home',
                frames: [{
                    id: 'frame-home',
                    type: 'FRAME',
                    name: 'Desktop',
                    x: 0,
                    y: 0,
                    width: 1280,
                    height: 800,
                    fills: [{ type: 'SOLID', color: '#ffffff' }],
                    children: [
                        {
                            id: 'el-title',
                            type: 'TEXT',
                            name: 'Title',
                            x: 40,
                            y: 24,
                            width: 320,
                            height: 40,
                            characters: 'MerryPak Home',
                            fontSize: 28,
                            fontWeight: '700',
                            fills: [{ type: 'SOLID', color: '#0f172a' }],
                        },
                        {
                            id: 'el-card',
                            type: 'FRAME',
                            name: 'Card',
                            x: 40,
                            y: 90,
                            width: 300,
                            height: 180,
                            fills: [{ type: 'SOLID', color: '#ffffff' }],
                            children: [
                                { id: 'el-card-title', type: 'TEXT', name: 'Card title', x: 12, y: 12, width: 200, height: 24, characters: 'Card', fills: [{ type: 'SOLID', color: '#111827' }] },
                            ],
                        },
                        { id: 'el-button', type: 'BUTTON', name: 'CTA', x: 400, y: 96, width: 160, height: 40, characters: 'Shop now', fills: [{ type: 'SOLID', color: '#f97316' }] },
                    ],
                }],
            }],
        },
    };
}

test('selection supports single, additive multi-select, toggle and clear', () => {
    assert.deepEqual(selectNode([], 'el-title'), ['el-title']);
    assert.deepEqual(selectNode(['el-title'], 'el-card', true), ['el-title', 'el-card']);
    assert.deepEqual(selectNode(['el-title', 'el-card'], 'el-title', true), ['el-card']);
    assert.deepEqual(selectNode(['el-title'], null), []);
});

test('snapping rounds to the grid and aligns to sibling edges within threshold', () => {
    assert.equal(snapValue(43), 40);
    assert.equal(snapValue(43, { disabled: true }), 43);
    const siblings = [{ x: 40, y: 90, width: 300, height: 180 }];
    const snapped = snapRectToSiblings({ x: 37, y: 92, width: 160, height: 40 }, siblings, { grid: SNAP_GRID, threshold: 8 });
    assert.equal(snapped.x, 40);
    assert.equal(snapped.y, 90);
    assert.ok(snapped.guides.includes('x:40'));
    assert.ok(snapped.guides.includes('y:90'));
});

test('move, resize and align leave the original scene immutable and preserve undo/redo exact states', () => {
    const original = sampleScene();
    const history = createSceneHistory(original);
    const moved = moveNodes(history.scene, ['el-title'], 24, 16, { snap: true });
    assert.equal(original.document.pages[0].frames[0].children[0].x, 40);
    assert.equal(history.commit(moved), true);
    assert.equal(history.scene.document.pages[0].frames[0].children[0].x, 64);
    assert.equal(history.scene.document.pages[0].frames[0].children[0].y, 40);

    const resized = resizeNode(history.scene, 'el-title', { width: 333, height: 51 }, { snap: true });
    assert.equal(history.commit(resized), true);
    assert.equal(history.scene.document.pages[0].frames[0].children[0].width, 336);
    assert.equal(history.scene.document.pages[0].frames[0].children[0].height, 48);

    const aligned = alignNodes(history.scene, ['el-title', 'el-button'], 'left');
    assert.equal(history.commit(aligned), true);
    const children = history.scene.document.pages[0].frames[0].children;
    assert.equal(children[0].x, children[2].x);

    const undone = history.undo();
    assert.deepEqual(undone, resized);
    const undoneAgain = history.undo();
    assert.deepEqual(undoneAgain, moved);
    const undoneThird = history.undo();
    assert.deepEqual(undoneThird, original);
    assert.equal(history.canUndo, false);
    const redone = history.redo();
    assert.deepEqual(redone, moved);
    const redoneTwice = history.redo();
    assert.deepEqual(redoneTwice, resized);
});

test('multi-select move snaps the selection bounds and keeps relative positions', () => {
    const scene = sampleScene();
    const moved = moveNodes(scene, ['el-title', 'el-button'], 13, 7, { snap: true });
    const children = moved.document.pages[0].frames[0].children;
    // Selection bbox left 416 -> snaps to 416 (multiple of 8); title x moves by same delta.
    const dxTitle = children[0].x - scene.document.pages[0].frames[0].children[0].x;
    const dxButton = children[2].x - scene.document.pages[0].frames[0].children[2].x;
    assert.equal(dxTitle, dxButton);
    assert.equal(children[0].y - scene.document.pages[0].frames[0].children[0].y, children[2].y - scene.document.pages[0].frames[0].children[2].y);
});

test('layers reflect real nested hierarchy and index reports absolute boxes', () => {
    const frame = rootFrame(sampleScene());
    const index = sceneNodeIndex(frame);
    assert.deepEqual([...index.byId.keys()], ['frame-home', 'el-title', 'el-card', 'el-card-title', 'el-button']);
    const childAbs = index.absOf.get('el-card-title');
    assert.deepEqual(childAbs, { x: 52, y: 102, width: 200, height: 24 });
});

test('inline text normalisation trims, collapses whitespace and ignores no-op edits', () => {
    const node = { characters: 'MerryPak Home' };
    assert.deepEqual(applySceneText(node, '  MerryPak   Saved \n'), { characters: 'MerryPak Saved' });
    assert.equal(applySceneText(node, 'MerryPak Home'), null);
    assert.equal(applySceneText(node, '   '), null);
});

test('property editing binds theme tokens for fill, typography, border, spacing and radius', () => {
    const scene = sampleScene();
    const tokens = { colors: ['#16a34a', '#0f172a'], font_sizes: ['32px', '18px'], spacing: ['24px', '12px'], radii: ['16px'] };
    const next = applyNodeProps(scene, ['el-title', 'el-card'], {
        fill: { token: 'colors', index: 0 },
        border: '#cbd5e1',
        borderWidth: 2,
        padding: { token: 'spacing', index: 0 },
        gap: '12px',
        fontSize: { token: 'font_sizes', index: 0 },
        fontWeight: '600',
        radius: { token: 'radii', index: 0 },
    }, { tokens });
    const title = next.document.pages[0].frames[0].children[0];
    const card = next.document.pages[0].frames[0].children[1];
    assert.deepEqual(title.fills, [{ type: 'SOLID', color: '#16a34a' }]);
    assert.equal(title.fontSize, 32);
    assert.equal(title.fontWeight, '600');
    assert.deepEqual(title.strokes, [{ type: 'SOLID', color: '#cbd5e1' }]);
    assert.equal(title.padding, 24);
    assert.equal(title.cornerRadius, 16);
    assert.equal(card.gap, 12);
    assert.equal(card.themeBindings.fill.token, 'colors');
    // Original scene untouched.
    assert.deepEqual(scene.document.pages[0].frames[0].children[0].fills, [{ type: 'SOLID', color: '#0f172a' }]);
});

test('nested frames, grids, reusable components and desktop/phone artboards are editable', () => {
    let scene = sampleScene();
    scene = addNodeToFrame(scene, 'el-card', {
        id: 'card-grid',
        type: 'FRAME',
        name: 'Grid',
        layoutMode: 'GRID',
        gridColumns: 3,
        componentId: 'product-card',
        x: 8,
        y: 48,
        width: 280,
        height: 100,
    });
    let grid = sceneNodeIndex(rootFrame(scene)).byId.get('card-grid');
    assert.equal(grid.layoutMode, 'GRID');
    assert.equal(grid.gridColumns, 3);
    assert.equal(grid.componentId, 'product-card');

    scene = applyNodeProps(scene, ['card-grid'], { gridColumns: 4, componentId: 'product-card-v2' });
    grid = sceneNodeIndex(rootFrame(scene)).byId.get('card-grid');
    assert.equal(grid.gridColumns, 4);
    assert.equal(grid.componentId, 'product-card-v2');

    const grouped = groupNodes(scene, ['el-title', 'el-button']);
    const group = grouped.document.pages[0].frames[0].children.find(n => n.id.startsWith('group-'));
    assert.ok(group);
    assert.equal(group.type, 'FRAME');
    assert.equal(group.children.length, 2);

    const phoneScene = ensureArtboard(grouped, 'phone');
    assert.equal(phoneScene.document.pages[0].frames.length, 2);
    assert.equal(artboardFor(phoneScene, 'phone').width, 390);
    assert.equal(artboardFor(phoneScene, 'desktop').width, 1280);
    const phoneId = artboardFor(phoneScene, 'phone').children[0].id;
    const editedPhone = moveNodes(phoneScene, [phoneId], 16, 0, { device: 'phone', snap: false });
    assert.equal(artboardFor(editedPhone, 'phone').children[0].x, artboardFor(phoneScene, 'phone').children[0].x + 16);
    assert.equal(artboardFor(editedPhone, 'desktop').children[0].x, artboardFor(phoneScene, 'desktop').children[0].x);
});

test('delete removes nested nodes without deleting the root frame', () => {
    const scene = sampleScene();
    const next = deleteNodes(scene, ['el-card-title', 'frame-home']);
    const frame = rootFrame(next);
    assert.equal(frame.id, 'frame-home');
    assert.equal(frame.children.find(n => n.id === 'el-card').children.length, 0);
});

test('scene editor API round-trips save, undo, redo and rejects a stale revision', async () => {
    let stored = sampleScene();
    const history = { undo: [], redo: [] };
    const calls = [];
    const fetchImpl = async (url, options = {}) => {
        calls.push({ url, method: options.method || 'GET' });
        const body = options.body ? JSON.parse(options.body) : {};
        const json = (status, data) => ({ ok: status >= 200 && status < 300, status, json: async () => data });
        if (url.endsWith('/scene-document')) return json(200, { revision: stored.revision, scene: stored, scene_path: 'planning/scenes/merrypak.pen' });
        if (url.endsWith('/scene-save')) {
            if (body.expected_revision !== stored.revision) return json(409, { detail: 'Scene revision conflict', current_revision: stored.revision });
            history.undo.push(JSON.parse(JSON.stringify(stored)));
            history.redo.length = 0;
            stored = { ...JSON.parse(JSON.stringify(body.scene)), revision: stored.revision + 1 };
            return json(200, { revision: stored.revision, scene: stored, can_undo: true, can_redo: false });
        }
        if (url.endsWith('/scene-undo')) {
            const target = history.undo.pop();
            history.redo.push(JSON.parse(JSON.stringify(stored)));
            stored = { ...target, revision: stored.revision + 1 };
            return json(200, { revision: stored.revision, scene: stored, can_undo: history.undo.length > 0, can_redo: true });
        }
        if (url.endsWith('/scene-redo')) {
            const target = history.redo.pop();
            history.undo.push(JSON.parse(JSON.stringify(stored)));
            stored = { ...target, revision: stored.revision + 1 };
            return json(200, { revision: stored.revision, scene: stored, can_undo: true, can_redo: false });
        }
        if (url.endsWith('/scene-html')) return json(200, { html: `<div>${stored.document.pages[0].frames[0].children[0].characters}</div>`, revision: stored.revision });
        if (url.endsWith('/scene')) return json(200, { exists: true, revision: stored.revision, design_tokens: { colors: ['#16a34a'], font_sizes: [], spacing: [], radii: [] }, root_frame: stored.document.pages[0].frames[0] });
        return json(404, { detail: 'Not found' });
    };
    const api = createSceneEditorApi({ baseUrl: '/api', workspaceId: 9, screenId: 'merrypak', fetchImpl });
    const loaded = await api.loadScene();
    assert.equal(loaded.revision, 1);
    const edited = applyNodeProps(loaded.scene, ['el-title'], { text: 'MerryPak Saved' });
    const saved = await api.saveScene(edited, 1);
    assert.equal(saved.revision, 2);
    assert.equal(saved.scene.document.pages[0].frames[0].children[0].characters, 'MerryPak Saved');

    const reloaded = await api.loadScene();
    assert.equal(reloaded.revision, 2);
    assert.equal(reloaded.scene.document.pages[0].frames[0].children[0].characters, 'MerryPak Saved');
    const html = await api.renderedHtml();
    assert.ok(html.html.includes('MerryPak Saved'));

    const stale = applyNodeProps(reloaded.scene, ['el-title'], { text: 'Stale Overwrite' });
    await assert.rejects(() => api.saveScene(stale, 1), (error) => {
        assert.equal(error.status, 409);
        assert.equal(error.code, 'scene-revision-conflict');
        assert.equal(error.current_revision, 2);
        return true;
    });

    const undone = await api.undo();
    assert.equal(undone.scene.document.pages[0].frames[0].children[0].characters, 'MerryPak Home');
    const redone = await api.redo();
    assert.equal(redone.scene.document.pages[0].frames[0].children[0].characters, 'MerryPak Saved');
    assert.ok(calls.some(call => call.url.endsWith('/scene-save') && call.method === 'POST'));
    assert.ok(!calls.some(call => call.url.includes('//')));
});
