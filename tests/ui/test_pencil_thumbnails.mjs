import { register } from 'node:module';
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';

register(new URL('./strip-query-loader.mjs', import.meta.url).href);

const planning = new URL('../../distr/gui/web/static/development/planning/', import.meta.url);
const read = (name) => readFileSync(new URL(name, planning), 'utf8');
const { buildIfaceModel, pencilThumbFor } = await import('../../distr/gui/web/static/development/planning/iface-model.js');
const { pageCaptureFor } = await import('../../distr/gui/web/static/development/planning/page-captures.js');

const thumb = { src: '/api/pencil?v=abc123', key: 'abc123', status: 'ready', label: 'Pencil draft' };

test('svg-free Pencil thumbnails resolve by screen id, screen key or route and never borrow a live capture', () => {
    const node = { route: '/shop', screenKey: 'shop' };
    assert.equal(pencilThumbFor({ pencil: { shop: thumb } }, node, 'shop', 'wf-shop'), thumb);
    assert.equal(pencilThumbFor({ pencil: { 'wf-shop': thumb } }, node, 'shop', 'wf-shop'), thumb);
    assert.equal(pencilThumbFor({ pencil: { '/shop': thumb } }, node, 'shop', 'wf-shop'), thumb);
    assert.equal(pencilThumbFor({ pages: { shop: { image: '/capture.png' } } }, node, 'shop', 'wf-shop'), null);
    const model = buildIfaceModel({
        screens: [{ id: 'wf-shop', label: 'Shop', attrs: { id: 'shop', route: '/shop' }, children: [] }],
        captures: { pages: {}, pencil: { shop: thumb } },
        includeOrphans: true,
    });
    assert.equal(model.nodes[0].pencil, thumb);
    assert.equal(model.nodes[0].shot, null);
});

test('pageCaptureFor keeps live screenshots and adds Pencil thumbnails separately', () => {
    const ws = {
        interface_shots: { shop: { image: '/capture.png', route: '/shop', health: { status_code: 200, redirected_to_login: false } } },
        interface_thumbnails: {
            shop: { src: thumb.src, key: thumb.key, status: 'ready' },
            ghost: { src: '', key: '', status: 'missing' },
        },
    };
    const captures = pageCaptureFor(ws);
    assert.equal(captures.pages.shop.image, '/capture.png?thumb=1');
    assert.deepEqual(captures.pencil.shop, thumb);
    assert.equal(captures.pencil.ghost, undefined);
});

test('sitemap cards render the Pencil draft thumbnail and keep fallbacks and cache busts aligned', () => {
    const canvas = read('iface-canvas.js');
    const conversation = read('conversation.js');
    const overview = readFileSync(new URL('./support/sitemap-overview.js', import.meta.url), 'utf8');
    assert.match(canvas, /iface-pencil-thumb/);
    assert.match(canvas, /Pencil draft/);
    assert.match(canvas, /iface-model\.js\?v=20270112-pencil1/);
    assert.match(canvas, /iface-shot-real/);
    assert.match(canvas, /iface-stencil-thumb/);
    assert.ok(canvas.indexOf('if (realShotSrc)') < canvas.indexOf("n.pencil?.status === 'ready'"), 'live capture wins over the Pencil draft');
    assert.match(canvas, /if \(!realShotSrc && \(node\.outline\?\.status === 'verified' \|\| node\.pencil\?\.status === 'ready'\)/, 'live updates are not suppressed by a Pencil thumbnail');
    assert.match(conversation, /appendPagePencil/);
    assert.match(conversation, /Pencil draft/);
    assert.match(conversation, /pencilThumbFor\(captures, node/);
    assert.match(conversation, /iface-model\.js\?v=20270112-pencil1/);
    assert.match(conversation, /iface-canvas\.js\?v=20270112-pencil1/);
    assert.match(conversation, /page-captures\.js\?v=20270112-pencil1/);
    assert.match(conversation, /shot-timeline-host\.js\?v=20270114-deterministic1/);
    assert.match(overview, /v\.pencil \|\| v\.outline/);
    assert.match(overview, /media\(v\.pencil \|\| v\.outline,'Pencil draft'\)/);
    const host = read('shot-timeline-host.js');
    assert.match(host, /iface-model\.js\?v=20270112-pencil1/);
    assert.match(read('index.js'), /conversation\.js\?v=20270114-deterministic1/);
    const app = readFileSync(new URL('../app.js', planning), 'utf8');
    assert.match(app, /planning\/index\.js\?v=20270114-deterministic1/);
});
