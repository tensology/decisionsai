import { register } from 'node:module';
import test from 'node:test';
import assert from 'node:assert/strict';
register(new URL('./strip-query-loader.mjs', import.meta.url).href);
const D = await import('../../distr/gui/web/static/development/planning/page-designer-source.js');

const SRC = [
    'screen "Services" route=/services',
    '  #| Lists the workshop services and links to booking.',
    '  heading "Our services"',
    '  row',
    '    button "Book" route=/book',
    '      #| primary call to action',
    '    text "From R250"',
    '  stack',
    '    input "Bike model" required',
].join('\n');
const page = () => D.designPage(SRC, 0);
const node = (p, label) => [...p.layers.values()].find(e => (e.node.label || e.node.type) === label);

test('remove deletes a widget with its annotations and selects its neighbour', () => {
    const p = page();
    const btn = node(p, 'Book');
    const out = D.removeWidget(SRC, btn.node, btn.parent);
    assert.ok(!out.source.includes('Book'));
    assert.ok(!out.source.includes('primary call to action'));
    assert.ok(out.source.includes('text "From R250"'));
    assert.equal(out.line, 4, 'falls back to the row when it was the first child');
    assert.ok(D.designPage(out.source, 0).valid);
});

test('remove deletes a container and its whole subtree', () => {
    const p = page();
    const row = node(p, 'row');
    const out = D.removeWidget(SRC, row.node, row.parent);
    assert.ok(!/Book|From R250|row/.test(out.source));
    assert.equal(out.line, 3, 'selects the previous sibling heading');
    assert.ok(D.designPage(out.source, 0).valid);
});

test('remove refuses the screen root and a missing parent', () => {
    const p = page();
    assert.equal(D.removeWidget(SRC, p.layers.get(1).node, null), null);
    assert.equal(D.removeWidget(SRC, node(p, 'Book').node, null), null);
});

test('moving a widget carries its annotation lines', () => {
    assert.ok(page().valid);
    const p = page();
    const btn = node(p, 'Book');
    const stack = node(p, 'stack');
    const out = D.moveWidget(SRC, btn.node, stack.node, stack.node.children.length);
    const lines = out.source.split('\n');
    const at = lines.indexOf('    button "Book" route=/book');
    assert.ok(at > lines.indexOf('  stack'));
    assert.equal(lines[at + 1], '      #| primary call to action');
    assert.ok(D.designPage(out.source, 0).valid);
});

test('editing a label keeps attributes and flags and escapes quotes', () => {
    const p = page();
    const field = node(p, 'Bike model');
    const out = D.editWidgetLabel(SRC, field.node, 'Bike "model" \\ size');
    const reparsed = D.designPage(out.source, 0);
    assert.ok(reparsed.valid);
    const edited = reparsed.layers.get(field.node.line).node;
    assert.equal(edited.label, 'Bike "model" \\ size');
    assert.equal(edited.attrs.required, 'true');
});

test('adding a widget lands after trailing annotations at the right depth', () => {
    const p = page();
    const row = node(p, 'row');
    const out = D.addWidget(SRC, row.node, 'button');
    assert.ok(D.designPage(out.source, 0).valid);
    assert.equal(out.source.split('\n')[out.line - 1], '    button "Button" w=160 h=36 pad="8 16" variant=primary change=add');
    assert.equal(D.addWidget(SRC, row.node, 'script'), null);
});

test('add inserts a dropped widget before the child it was dropped on', () => {
    const p = page();
    const row = node(p, 'row');
    const out = D.addWidget(SRC, row.node, 'text', 1);
    const lines = out.source.split('\n');
    assert.equal(lines[out.line - 1], '    text "Text" fs=14 change=add');
    assert.ok(lines.indexOf('    text "Text" fs=14 change=add') < lines.indexOf('    text "From R250"'));
    assert.ok(lines.indexOf('      #| primary call to action') < lines.indexOf('    text "Text" fs=14 change=add'), 'stays after the button note');
    assert.ok(D.designPage(out.source, 0).valid);
});

test('add at index 0 goes first and past the end appends', () => {
    const p = page();
    const stack = node(p, 'stack');
    const first = D.addWidget(SRC, stack.node, 'button', 0).source.split('\n');
    assert.ok(first.indexOf('    button "Button" w=160 h=36 pad="8 16" variant=primary change=add') < first.indexOf('    input "Bike model" required'));
    const last = D.addWidget(SRC, stack.node, 'button', 9).source.split('\n');
    assert.equal(last.at(-1), '    button "Button" w=160 h=36 pad="8 16" variant=primary change=add');
});

test('Phase 3: wireframe.js accepts uses=none, erd=, state=, and injects DESIGN.md tokens', async () => {
    const { parseWireframe, renderWireframe } = await import('../../distr/gui/web/static/development/planning/wireframe.js');
    const src = [
        'screen "My Orders" id=orders route=/shop/orders uses=none',
        '  input "Search orders" erd="orders.reference" state="populated"',
        '  text "No orders yet" state="empty"',
    ].join('\n');
    const ast = parseWireframe(src);
    assert.equal(ast.diagnostics.filter(d => d.severity === 'error').length, 0);
    const rendered = renderWireframe(src, 'My Orders', 'orders', [], {
        designTokens: { colors: { primary: '#00adef', link: '#075985', surface: '#ffffff', text: '#000000' }, rounded: { md: '6px' } },
    });
    assert.equal(rendered.diagnostics.filter(d => d.severity === 'error').length, 0);
    assert.ok(rendered.html.includes('--wf-primary:#00adef'), 'injects DESIGN.md primary color');
    assert.ok(rendered.html.includes('--wf-link:#075985'), 'injects DESIGN.md link color');
    assert.ok(rendered.html.includes('--wf-radius-md:6px'), 'injects DESIGN.md radius');
});

test('Phase 4: lintStencilPage flags missing empty state, duplicate title, and broken @mentions', () => {
    const src = [
        'screen "My Orders" id=orders route=/shop/orders',
        '  heading "My Orders"',
        '  input "Search orders" erd="orders.reference" spec="Filter @table:orders.reference and @table:ghost.id"',
        '  table "Orders"',
    ].join('\n');
    const m = D.designPage(src, 0);
    const findings = D.lintStencilPage(m, '', { erdTables: ['orders', 'customers'] });
    const codes = findings.map(f => f.code);
    assert.ok(codes.includes('MISSING_EMPTY_STATE'), 'flags missing empty state for data table');
    assert.ok(codes.includes('DUPLICATE_TITLE'), 'flags heading duplicating page title');
    assert.ok(codes.includes('BROKEN_MENTION'), 'flags unresolved @table:ghost.id');
    assert.equal(findings.filter(f => f.code === 'BROKEN_MENTION').length, 1, 'valid @table:orders.reference passes');
});
