import { register } from 'node:module';
import test from 'node:test';
import assert from 'node:assert/strict';

register(new URL('./strip-query-loader.mjs', import.meta.url).href);

const { Bound, linePolygonIntersects } = await import('../../distr/gui/web/static/development/planning/canvas-gfx/bound.js');
const { AStarRunner, PriorityQueue } = await import('../../distr/gui/web/static/development/planning/canvas-gfx/a-star.js');
const {
    computeBestPorts,
    generateOrthogonalPath,
    longestSegmentMidpoint,
    pointsToRoundedSvgPath,
    resolveConnectorDragPoint,
} = await import('../../distr/gui/web/static/development/planning/canvas-gfx/connector-router.js');
const { SpatialGrid } = await import('../../distr/gui/web/static/development/planning/canvas-gfx/spatial-grid.js');
const { AdaptiveStrideController, SnapEngine, alignItems, distributeItems } = await import('../../distr/gui/web/static/development/planning/canvas-gfx/snap-engine.js');
const { orthogonalRelationPath } = await import('../../distr/gui/web/static/development/planning/erd/geometry.js');

function segmentsCrossBox(pts, box) {
    const inner = Bound.from(box).expand(-1);
    for (let i = 0; i < pts.length - 1; i++) {
        if (linePolygonIntersects(pts[i], pts[i + 1], inner.points)) return true;
        if (inner.isPointInBound(pts[i], 0) || inner.isPointInBound(pts[i + 1], 0)) return true;
    }
    return false;
}

test('Bound geometry operations and PriorityQueue ordering', () => {
    const a = new Bound(10, 20, 100, 50);
    assert.deepEqual(a.center, [60, 45]);
    assert.equal(a.expand(10).w, 120);
    assert.equal(a.contains(new Bound(20, 30, 10, 10)), true);
    assert.equal(a.intersects(new Bound(100, 60, 20, 20)), true);

    const pq = new PriorityQueue((x, y) => x - y);
    pq.enqueue('c', 30);
    pq.enqueue('a', 5);
    pq.enqueue('b', 15);
    assert.equal(pq.dequeue(), 'a');
    assert.equal(pq.dequeue(), 'b');
    assert.equal(pq.dequeue(), 'c');
    assert.equal(pq.empty(), true);
});

test('generateOrthogonalPath avoids intermediate obstacle boxes and minimizes turns', () => {
    const startBound = { x: 0, y: 100, w: 200, h: 168 };
    const endBound = { x: 600, y: 100, w: 200, h: 168 };
    const blocker = { x: 300, y: 80, w: 200, h: 210 };
    const { startPoint, endPoint } = computeBestPorts(startBound, endBound);
    const pts = generateOrthogonalPath({
        startBound,
        endBound,
        startPoint,
        endPoint,
        obstacles: [blocker],
        pad: 18,
    });
    assert.ok(pts.length >= 4, 'routed around blocker with orthogonal segments');
    for (let i = 0; i < pts.length - 1; i++) {
        const orthogonal = Math.abs(pts[i][0] - pts[i + 1][0]) < 0.05 || Math.abs(pts[i][1] - pts[i + 1][1]) < 0.05;
        assert.equal(orthogonal, true, `segment ${i} must be axis-aligned`);
    }
    assert.equal(segmentsCrossBox(pts, blocker), false, 'path must not intersect obstacle card');
    const svg = pointsToRoundedSvgPath(pts, 8);
    assert.ok(svg.startsWith('M') && svg.includes('Q'));
    const mid = longestSegmentMidpoint(pts);
    assert.equal(mid.length, 2);
});

test('AStarRunner respects maxSteps cap without hanging on unreachable targets', () => {
    const runner = new AStarRunner([[0, 0, 0], [100, 0, 0]], [0, 0, 0], [500, 500, 0], [0, 0, 0], [500, 500, 0], [], [], 10);
    runner.run();
    assert.equal(runner.complete, true);
    assert.equal(runner.reached, false);
});

test('resolveConnectorDragPoint snaps to 15-degree increments when Shift is held', () => {
    const origin = [100, 100];
    const free = resolveConnectorDragPoint({ origin, point: [200, 112], shift: false });
    assert.deepEqual(free, { point: [200, 112], snapped: false });

    const snapped0 = resolveConnectorDragPoint({ origin, point: [200, 108], shift: true });
    assert.equal(snapped0.snapped, true);
    assert.ok(Math.abs(snapped0.point[1] - 100) < 0.01);

    const snapped45 = resolveConnectorDragPoint({ origin, point: [200, 198], shift: true });
    assert.equal(snapped45.snapped, true);
    const angle = Math.atan2(snapped45.point[1] - 100, snapped45.point[0] - 100) * 180 / Math.PI;
    assert.ok(Math.abs(angle - 45) < 0.2);
});

test('SpatialGrid indexes and queries bounds accurately', () => {
    const grid = new SpatialGrid(200);
    grid.insert('a', { x: 10, y: 10, w: 100, h: 100 });
    grid.insert('b', { x: 500, y: 500, w: 100, h: 100 });
    grid.insert('c', { x: 180, y: 180, w: 80, h: 80 });

    assert.deepEqual(grid.search({ x: 0, y: 0, w: 150, h: 150 }).sort(), ['a']);
    assert.deepEqual(grid.search({ x: 150, y: 150, w: 400, h: 400 }).sort(), ['b', 'c']);
    grid.update('b', { x: 50, y: 50, w: 40, h: 40 });
    assert.deepEqual(grid.search({ x: 0, y: 0, w: 150, h: 150 }).sort(), ['a', 'b']);
    grid.remove('a');
    assert.deepEqual(grid.search({ x: 0, y: 0, w: 150, h: 150 }), ['b']);
});

test('SnapEngine aligns edges/centers, detects equal gaps, and stride controller adapts', () => {
    const snap = new SnapEngine();
    const refs = [
        { key: 'n1', x: 100, y: 100, w: 200, h: 100 },
        { key: 'n2', x: 360, y: 100, w: 200, h: 100 }, // 60px gap
    ];
    snap.setMovingBounds(['m'], refs);

    // Edge snap within 8px
    const edgeSnap = snap.align({ x: 104, y: 260, w: 200, h: 100 }, 1);
    assert.equal(edgeSnap.dx, -4);
    assert.ok(edgeSnap.guides.some(g => g.axis === 'x' && g.pos === 100));

    // Equal spacing snap to the right of n2 (n2.maxX + 60 = 620)
    const distSnap = snap.align({ x: 623, y: 135, w: 200, h: 100 }, 1);
    assert.equal(distSnap.dx, -3);
    assert.ok(distSnap.gaps.length >= 2);

    // Stride throttling under heavy cost
    const stride = new AdaptiveStrideController({ heavyCostMs: 5, recoveryCostMs: 2, maxStride: 3 });
    stride.reportCost(10);
    assert.equal(stride.shouldSkip(), false); // tick 0
    assert.equal(stride.shouldSkip(), true);  // tick 1 skipped at stride=2
});

test('alignItems and distributeItems compute exact multi-select coordinates', () => {
    const items = [
        { key: 'a', x: 10, y: 20, w: 100, h: 60 },
        { key: 'b', x: 250, y: 40, w: 100, h: 80 },
        { key: 'c', x: 400, y: 10, w: 100, h: 60 },
    ];
    assert.deepEqual(alignItems(items, 'top').map(u => u.y), [10, 10, 10]);
    assert.deepEqual(alignItems(items, 'left').map(u => u.x), [10, 10, 10]);
    const dist = distributeItems(items, 'h');
    assert.deepEqual(dist.map(u => u.x), [10, 205, 400]);
});

test('erd/geometry.js orthogonalRelationPath routes around obstacle tables', () => {
    const t1 = { name: 'a', x: 0, y: 0, fields: [{ name: 'id' }] };
    const t2 = { name: 'b', x: 600, y: 0, fields: [{ name: 'id' }] };
    const mid = { name: 'c', x: 260, y: -20, fields: [{ name: 'id' }, { name: 'name' }, { name: 'email' }] };
    const geom = orthogonalRelationPath(t1, t2, [t1, t2, mid]);
    assert.ok(geom.path.startsWith('M'));
    assert.equal(geom.mid.length, 2);
});
