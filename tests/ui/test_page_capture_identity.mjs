import test from 'node:test';
import assert from 'node:assert/strict';
import { pageCaptureFor } from '../../distr/gui/web/static/development/planning/page-captures.js';
import { nodeHealthState, pencilThumbFor } from '../../distr/gui/web/static/development/planning/iface-model.js';

test('pageCaptureFor quarantines mismatched captures and blocks derived login thumbnails while preserving manual scenes', () => {
    const workspace = {
        has_site_map: true,
        interface_shots: {
            home: {
                image: '/shots/home',
                route: '/',
                current: true,
                quarantined: false,
                health: { status_code: 200, redirected_to_login: false },
                identity: { valid: true, quarantined: false },
            },
            orders: {
                image: '/shots/orders',
                route: '/shop/orders',
                current: false,
                quarantined: true,
                quarantine_reason: 'guest_login_redirect',
                health: { status_code: 200, redirected_to_login: true },
                identity: { valid: false, quarantined: true, quarantine_reason: 'guest_login_redirect' },
            },
            profile: {
                image: '/shots/profile',
                route: '/account/profile',
                current: false,
                quarantined: true,
                quarantine_reason: 'guest_login_redirect',
                identity: { valid: false, quarantined: true, quarantine_reason: 'guest_login_redirect' },
            },
        },
        interface_thumbnails: {
            home: { src: '/thumb/home', status: 'ready', source: 'capture', key: 'h1' },
            orders: { src: '/thumb/orders', status: 'ready', source: 'capture', key: 'o1' },
            profile: { src: '/thumb/profile', status: 'ready', source: 'scene', key: 'p1' },
        },
    };

    const cap = pageCaptureFor(workspace);
    assert.ok(cap.pages.home);
    assert.equal(cap.pages.orders, undefined);
    assert.ok(cap.quarantined.orders);
    assert.equal(cap.quarantined.orders.reason, 'guest_login_redirect');

    // Home keeps its capture-derived thumbnail; quarantined Orders loses its fake thumbnail; Profile keeps its manual scene!
    assert.ok(pencilThumbFor(cap, { id: 'home', route: '/' }, 'home', 'home'));
    assert.equal(pencilThumbFor(cap, { id: 'orders', route: '/shop/orders' }, 'orders', 'orders'), null);
    assert.equal(pencilThumbFor(cap, { id: 'profile', route: '/account/profile' }, 'profile', 'profile')?.source, 'scene');

    const ordersHealth = nodeHealthState({ id: 'orders', route: '/shop/orders' }, null, cap.quarantined.orders);
    assert.equal(ordersHealth.status, 'auth');
    assert.equal(ordersHealth.label, 'Auth-gated');
});
