import { register } from 'node:module';
import test from 'node:test';
import assert from 'node:assert/strict';

register(new URL('./strip-query-loader.mjs', import.meta.url).href);

const {
    designPage,
    insertLibraryWire,
    lcsScore,
    rankInsertEntries,
    removeWidgets,
    renderMiniBlockThumb,
    wrapWidgets,
} = await import('../../distr/gui/web/static/development/planning/page-designer-source.js');

const SAMPLE_WIRE = [
    'screen "Dashboard" id=dash route=/dashboard layout=v2',
    '  stack',
    '    heading "Overview" fs=24',
    '    text "Summary metrics" fs=14',
    '    button "Create" variant=primary',
    '    text "Footer hint" fs=12',
].join('\n');

test('lcsScore and rankInsertEntries prioritize prefix and substring matches over fuzzy matches', () => {
    assert.equal(lcsScore('btn', 'button'), 3);
    const entries = [
        { id: '1', label: 'Hero Banner', desc: 'Landing top block' },
        { id: '2', label: 'Button', desc: 'Action trigger' },
        { id: '3', label: 'Data Table', desc: 'Searchable rows' },
    ];
    const ranked = rankInsertEntries('but', entries);
    assert.equal(ranked[0].label, 'Button');
    const fuzzy = rankInsertEntries('hro', entries);
    assert.equal(fuzzy[0].label, 'Hero Banner');
});

test('insertLibraryWire strips outer screen header and indents into target layout', () => {
    const page = designPage(SAMPLE_WIRE, 0);
    const stack = page.root.children[0];
    const wireSnippet = [
        'screen "Card Template" route=/tpl',
        '  card w=fill pad="16"',
        '    heading "Nested"',
    ].join('\n');
    const res = insertLibraryWire(SAMPLE_WIRE, stack, wireSnippet);
    assert.ok(res);
    assert.equal(res.source.includes('Card Template'), false);
    const nextPage = designPage(res.source, 0);
    assert.equal(nextPage.valid, true);
    assert.ok(res.source.includes('    card w=fill pad="16"'));
    assert.ok(res.source.includes('      heading "Nested"'));
});

test('wrapWidgets wraps multiple sibling layers in a row or card in one atomic edit', () => {
    const page = designPage(SAMPLE_WIRE, 0);
    const stack = page.root.children[0];
    const children = stack.children;
    const picked = [children[1], children[2]]; // text + button
    const res = wrapWidgets(SAMPLE_WIRE, picked, stack, 'row');
    assert.ok(res);
    const nextPage = designPage(res.source, 0);
    assert.equal(nextPage.valid, true);
    const rowNode = nextPage.root.children[0].children.find(c => c.type === 'row');
    assert.ok(rowNode);
    assert.equal(rowNode.children.length, 2);
    assert.equal(rowNode.children[0].label, 'Summary metrics');
    assert.equal(rowNode.children[1].label, 'Create');
});

test('removeWidgets deletes multiple sibling layers cleanly', () => {
    const page = designPage(SAMPLE_WIRE, 0);
    const stack = page.root.children[0];
    const children = stack.children;
    const res = removeWidgets(SAMPLE_WIRE, [children[1], children[3]], stack);
    assert.ok(res);
    const nextPage = designPage(res.source, 0);
    assert.equal(nextPage.valid, true);
    assert.deepEqual(nextPage.root.children[0].children.map(c => c.label), ['Overview', 'Create']);
});

test('renderMiniBlockThumb produces crisp schematic SVGs for widgets, presets, and library stencils', () => {
    const btnThumb = renderMiniBlockThumb({ kind: 'widget', widgetKey: 'button' });
    assert.ok(btnThumb.startsWith('<svg ') && btnThumb.includes('viewBox="0 0 64 40"'));
    assert.ok(btnThumb.includes('#f97316'));

    const heroThumb = renderMiniBlockThumb({ kind: 'preset', presetKey: 'hero' });
    assert.ok(heroThumb.startsWith('<svg ') && heroThumb.includes('</svg>'));

    const libThumb = renderMiniBlockThumb({ kind: 'library', wire: 'screen "X" route=/x\n  header "Top"\n  grid columns=2\n    card "A"' });
    assert.ok(libThumb.startsWith('<svg ') && libThumb.includes('#1e293b'));
});
