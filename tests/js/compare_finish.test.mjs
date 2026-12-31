import assert from 'node:assert/strict';
import test from 'node:test';
import {
    withTimeout, loadCompareEvidence, verifyCompareImages, compareVariantReason,
} from '../../distr/gui/web/static/development/planning/fidelity-compare.js';
import { loadCaptureImage } from '../../distr/gui/web/static/development/planning/stencil-comparison.js';

const timed = (promise, ms, label) => Promise.race([
    promise,
    new Promise((_, reject) => setTimeout(() => reject(new Error(`unbounded wait: ${label}`)), ms)),
]);

function fakeImage() {
    const listeners = new Map();
    return {
        src: '',
        addEventListener(type, fn) {
            if (!listeners.has(type)) listeners.set(type, new Set());
            listeners.get(type).add(fn);
        },
        removeEventListener(type, fn) { listeners.get(type)?.delete(fn); },
        emit(type) { for (const fn of [...(listeners.get(type) || [])]) fn(); },
        listenerCount(type) { return listeners.get(type)?.size || 0; },
    };
}

const pageWith = (overrides = {}) => ({
    route: '/x', aliases: [], variants: [{ role: 'guest', state: 'public', viewport: 'desktop', capture: 'c', outline: 'o', status: 'verified', ...overrides }],
});

test('a stalled Compare wait times out and aborts its signal', async () => {
    let sawSignal;
    await assert.rejects(timed(withTimeout((signal) => {
        sawSignal = signal;
        return new Promise(() => {});
    }, 25), 500, 'withTimeout deadline'), error => error.name === 'TimeoutError');
    assert.equal(sawSignal.aborted, true);
});

test('failed or stalled final renders reject instead of hanging', async () => {
    const capture = { decode: async () => {}, naturalWidth: 1280, naturalHeight: 800 };
    const broken = { decode: async () => { throw new Error('decode failed'); }, naturalWidth: 1280, naturalHeight: 800 };
    await assert.rejects(timed(verifyCompareImages(capture, broken, 1280, { timeoutMs: 100 }), 500, 'failed render'), /decode failed/);
    const stalled = { decode: () => new Promise(() => {}), naturalWidth: 1280, naturalHeight: 800 };
    await assert.rejects(timed(verifyCompareImages(stalled, stalled, 1280, { timeoutMs: 25 }), 500, 'stalled render'),
        error => error.name === 'TimeoutError');
});

test('a missing capture is reported without waiting for images', async () => {
    assert.match(compareVariantReason({ status: 'verified' }), /Missing independent pair/);
    assert.match(compareVariantReason({ status: 'unverified', reason: 'Not captured' }), /Not captured/);
    assert.equal(compareVariantReason({ capture: 'a', outline: 'b', status: 'verified' }), '');
    const empty = await timed(loadCompareEvidence(async () => ({ project: 1, pages: [{ route: '/x', aliases: [], variants: [] }] }),
        { project: 1, route: '/x', timeoutMs: 30 }), 500, 'missing capture');
    assert.equal(empty.status, 'empty');
});

test('closing mid-run cancels the load and rejects stale late completions', async () => {
    const controller = new AbortController();
    let passedSignal;
    const pending = loadCompareEvidence((signal) => {
        passedSignal = signal;
        return new Promise(resolve => setTimeout(() => resolve({ project: 1, pages: [pageWith()] }), 80));
    }, { project: 1, route: '/x', timeoutMs: 500, signal: controller.signal });
    controller.abort();
    await assert.rejects(timed(pending, 100, 'mid-run close'), error => error.name === 'AbortError');
    assert.equal(passedSignal.aborted, true);

    let releaseLate;
    const gate = new Promise(resolve => { releaseLate = resolve; });
    const stale = loadCompareEvidence(() => gate, { project: 1, route: '/x', timeoutMs: 200, isAlive: () => false });
    releaseLate({ project: 1, pages: [pageWith()] });
    assert.equal((await timed(stale, 100, 'stale completion')).stale, true);
});

test('capture images report missing, failed, timed-out and closed loads without leaving listeners', async () => {
    await assert.rejects(timed(loadCaptureImage(fakeImage(), '', { timeoutMs: 20 }), 300, 'missing capture'), /Capture unavailable/);

    const failed = fakeImage();
    const failedLoad = loadCaptureImage(failed, '/missing.png', { timeoutMs: 200 });
    failed.emit('error');
    await assert.rejects(timed(failedLoad, 300, 'failed image'), /Capture unavailable/);
    assert.equal(failed.listenerCount('load'), 0);

    const stalled = fakeImage();
    await assert.rejects(timed(loadCaptureImage(stalled, '/stalled.png', { timeoutMs: 20 }), 300, 'stalled image'),
        error => error.name === 'TimeoutError');
    assert.equal(stalled.listenerCount('load'), 0);

    const controller = new AbortController();
    const closed = fakeImage();
    const closedLoad = loadCaptureImage(closed, '/slow.png', { timeoutMs: 500, signal: controller.signal });
    controller.abort();
    await assert.rejects(timed(closedLoad, 100, 'mid-run close image'), error => error.name === 'AbortError');
    assert.equal(closed.listenerCount('load'), 0);

    const ok = fakeImage();
    const okLoad = loadCaptureImage(ok, '/ok.png', { timeoutMs: 200 });
    ok.emit('load');
    await okLoad;
    assert.equal(ok.src, '/ok.png');
    assert.equal(ok.listenerCount('load'), 0);
});

test('Compare runs Home, Orders, and Checkout 3x each, handles close/reopen cancellation, and rejects hard-fail variants', async () => {
    const routes = ['/', '/shop/orders', '/shop/checkout'];
    for (const route of routes) {
        for (let attempt = 0; attempt < 3; attempt += 1) {
            const c1 = new AbortController();
            let passedSignal = null;
            const first = loadCompareEvidence((signal) => {
                passedSignal = signal;
                return new Promise(() => {});
            }, { project: 2, route, timeoutMs: 500, signal: c1.signal });
            await Promise.resolve();
            c1.abort();
            await assert.rejects(timed(first, 150, `close mid-render ${route}#${attempt}`), error => error.name === 'AbortError');
            assert.equal(passedSignal?.aborted, true);

            // Reopen succeeds cleanly with independent matched pair
            const reopened = await timed(loadCompareEvidence(async () => ({
                project: 2,
                pages: [{
                    route,
                    aliases: [],
                    variants: [{ role: route === '/' ? 'guest' : 'customer', state: 'populated', viewport: 'desktop', capture: `${route}-cap`, outline: `${route}-out`, status: 'verified' }],
                }],
            }), { project: 2, route, timeoutMs: 200 }), 300, `reopen ${route}#${attempt}`);
            assert.equal(reopened.status, 'ready');
            assert.equal(compareVariantReason(reopened.page.variants[0]), '');
        }
    }

    // Hard-fail checks always reject regardless of capture/outline presence
    assert.match(compareVariantReason({ capture: 'c', outline: 'o', status: 'verified', identity_mismatch: true }), /Wrong identity/);
    assert.match(compareVariantReason({ capture: 'c', outline: 'o', status: 'verified', clipping: true }), /Clipping/);
    assert.match(compareVariantReason({ capture: 'c', outline: 'o', status: 'verified', missing_actions: ['order-pdf-btn'] }), /Missing actions/);
    assert.match(compareVariantReason({ capture: 'c', outline: 'o', status: 'verified', misleading_labels: ['orders-h1'] }), /Misleading labels/);
});
