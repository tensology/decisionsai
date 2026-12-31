import { register } from 'node:module';
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

register(new URL('./strip-query-loader.mjs', import.meta.url).href);

const M = await import('../../distr/gui/web/static/development/planning/iface-model.js');
const { cleanNotes, buildLayoutPayload, noteDropTarget, countSitemapPages, buildIfaceModel } = M;

const planning = new URL('../../distr/gui/web/static/development/planning/', import.meta.url);
const read = (name) => readFileSync(new URL(name, planning), 'utf8');

test('sticky note layout serialization sanitizes notes and keeps them beside pins', () => {
    const nodes = { home: { x: 10, y: 20, pinned: true } };
    const notes = [
        { id: 'note-a', text: '  Remember the empty state  ', x: 120.456, y: 80.111 },
        { id: 'note-b', text: 'Second', x: 300, y: 40 },
        { id: 'note-a', text: 'duplicate id ignored', x: 0, y: 0 },
        { id: 'bad id', text: 'bad id', x: 0, y: 0 },
        { id: 'note-c', text: '   ', x: 0, y: 0 },
        { id: 'note-d', text: 'bad coords', x: 'nope', y: 0 },
        { id: 'note-e', text: 'out of range', x: 1e9, y: 0 },
    ];
    const payload = buildLayoutPayload(nodes, notes);
    assert.deepEqual(payload.nodes, nodes);
    assert.deepEqual(payload.notes, [
        { id: 'note-a', text: 'Remember the empty state', x: 120.46, y: 80.11 },
        { id: 'note-b', text: 'Second', x: 300, y: 40 },
    ]);
    const roundTrip = JSON.parse(JSON.stringify(payload));
    assert.deepEqual(cleanNotes(roundTrip.notes), payload.notes);
    assert.match('line one\r\nline two', /\r\n/);
    assert.equal(cleanNotes([{ id: 'n1', text: 'line one\r\nline two', x: 0, y: 0 }])[0].text, 'line one\nline two');
});

test('note drop hit-testing ignores the dragged note so it cannot mask a page card', () => {
    const boxes = [
        { id: 'w:home', x: 100, y: 100, w: 200, h: 168 },
        { id: 'note:drag', x: 120, y: 120, w: 184, h: 90 },
        { id: 'note:other', x: 600, y: 100, w: 184, h: 90 },
    ];
    assert.equal(noteDropTarget(boxes, { x: 150, y: 150 }, 'note:drag'), 'w:home');
    assert.equal(noteDropTarget(boxes, { x: 620, y: 120 }, 'note:drag'), 'note:other');
    assert.equal(noteDropTarget(boxes, { x: 20, y: 20 }, 'note:drag'), null);
    assert.equal(noteDropTarget(boxes, { x: 150, y: 150 }, null), 'note:drag');
});

test('sticky notes never enter the sitemap page count', () => {
    const model = buildIfaceModel({
        screens: [
            { id: 'home', label: 'Home', attrs: { id: 'home', route: '/' }, children: [] },
            { id: 'shop', label: 'Shop', attrs: { id: 'shop', route: '/shop' }, children: [] },
        ],
    });
    const before = countSitemapPages(model.nodes);
    assert.equal(before, 2);
    const withNoteEntries = [...model.nodes, { key: 'note-1', kind: 'note', __note: true, label: 'Note' }];
    assert.equal(countSitemapPages(withNoteEntries), before);
    const conversation = read('conversation.js');
    assert.match(conversation, /const pages = countSitemapPages\(model\.nodes\);/);
});

test('note saves persist in scoped view and notes refresh after rescan', () => {
    const conversation = read('conversation.js');
    assert.match(conversation, /onNotesChange: \(nextNotes\) => \{/);
    const block = conversation.slice(conversation.indexOf('onNotesChange: (nextNotes) => {'), conversation.indexOf('onAddPage:', conversation.indexOf('onNotesChange: (nextNotes) => {')));
    assert.ok(block.includes("path(session, '/interface-layout')"), 'note PUT uses the planning layout API');
    assert.ok(block.includes('buildLayoutPayload(session.ifaceLayout || {}, session.ifaceNotes)'), 'note PUT carries pins and notes');
    assert.ok(!/if \(scoped\)/.test(block), 'note PUT is not skipped in scoped view');
    assert.match(conversation, /await ensureIfaceLayout\(session, \{ refresh: true \}\);/);
    assert.match(conversation, /if \(refresh \|\| !Array\.isArray\(session\.ifaceNotes\)\) session\.ifaceNotes = incomingNotes;/);
});

test('note-only layouts re-render after hard reload and refresh awaits its own GET', () => {
    const conversation = read('conversation.js');
    assert.match(conversation, /\(Object\.keys\(incoming\)\.length \|\| incomingNotes\.length\)/, 'note-only layout triggers the initial remount');
    assert.match(conversation, /session\.ifaceLayoutPromise = refresh && previous \? previous\.catch\(\(\) => \{\}\)\.then\(load\) : load\(\);/, 'refresh is not masked by the stale promise');
    assert.ok(!/return previous \|\| session\.ifaceLayoutPromise/.test(conversation), 'ensureIfaceLayout no longer returns the stale previous promise');
});

test('iface-model cache-bust version is aligned on all planning imports', () => {
    const version = '20270112-pencil1';
    for (const file of ['iface-canvas.js', 'conversation.js', 'shot-timeline-host.js']) {
        const source = read(file);
        const match = source.match(/iface-model\.js\?v=([^']+)/);
        assert.ok(match, `${file} imports iface-model.js`);
        assert.equal(match[1], version, `${file} uses the bumped model version`);
    }
    const canvas = read('iface-canvas.js');
    assert.ok(canvas.includes('temporarily') === false);
    assert.ok(canvas.includes("card.style.pointerEvents = 'none'"), 'dragged note releases pointer events');
    assert.ok(canvas.includes('noteDropTarget(boxes, { x: ev.clientX, y: ev.clientY }, note.id)'), 'drop detection excludes the dragged note');
});

test('drag-save keeps empty drafts and destroy flushes pending note edits', () => {
    const canvas = read('iface-canvas.js');
    assert.ok(!canvas.includes('notes = cleaned'), 'persistNotes keeps the in-memory note objects');
    assert.ok(canvas.includes('opts.onNotesChange?.(cleanNotes(notes))'), 'persistNotes only cleans the outgoing payload');
    assert.ok(/hadPendingNotes[\s\S]{0,160}persistNotes\(\)/.test(canvas), 'destroy flushes debounced note saves');
    const conversation = read('conversation.js');
    assert.ok(conversation.includes('if (session.ifaceLayoutLoaded) saveNotes();'), 'notes wait for persisted pins before PUT');
});

test('pinning a card never erases persisted notes before the layout load settles', () => {
    const conversation = read('conversation.js');
    const start = conversation.indexOf('onPin: (nodes) => {');
    const block = conversation.slice(start, conversation.indexOf('onNotesChange:', start));
    assert.ok(block.includes('if (session.ifaceLayoutLoaded) savePins();'), 'pin save waits for the initial layout load');
    assert.ok(block.includes('else ensureIfaceLayout(session).then(savePins);'), 'pin save chains the layout load');
    assert.ok(block.includes('session.ifaceLayoutLoaded && !session.ifaceLayoutError'), 'failed layout load falls back to a nodes-only payload');
    assert.ok(/\? buildLayoutPayload\(nodes, session\.ifaceNotes\)\s*: \{ nodes \}/.test(block), 'nodes-only PUT omits notes so the server keeps them');
    assert.ok(conversation.includes('session.ifaceLayoutError = true;'), 'failed load is flagged');
    const css = read('styles.css');
    assert.match(css, /\.iface-note-del \{[^}]*height: 24px/, 'delete button meets the 24px hit-target minimum');
});

test('planning stylesheet cache-bust covers sticky note styles', () => {
    const shell = readFileSync(new URL('../../distr/gui/web/static/development/styles.css', import.meta.url), 'utf8');
    const match = shell.match(/\.\/planning\/styles\.css\?v=([^']+)/);
    assert.ok(match, 'development shell imports planning styles');
    assert.notEqual(match[1], '20261226-video-ux1', 'planning stylesheet version was bumped for notes');
});
