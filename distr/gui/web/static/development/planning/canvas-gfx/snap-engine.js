// Ported from AFFiNE BlockSuite (MIT License):
// blocksuite/affine/gfx/pointer/src/snap/{snap-overlay.ts, adaptive-load-controller.ts}
// Magnetic alignment guides, equal-gap distribution snapping, and multi-select align/distribute helpers.

import { Bound, almostEqual } from './bound.js';

const ALIGN_THRESHOLD = 8;
const DISTRIBUTE_MAX_CANDIDATES = 160;
const DISTRIBUTE_MAX_COST_MS = 5;
const DISTRIBUTE_COOLDOWN_FRAMES = 2;

export class AdaptiveStrideController {
    constructor({ heavyCostMs = 5, maxStride = 3, recoveryCostMs = 2 } = {}) {
        this._heavyCostMs = heavyCostMs;
        this._maxStride = maxStride;
        this._recoveryCostMs = recoveryCostMs;
        this._stride = 1;
        this._ticks = 0;
    }

    reportCost(costMs) {
        if (costMs > this._heavyCostMs) {
            this._stride = Math.min(this._maxStride, this._stride + 1);
        } else if (costMs < this._recoveryCostMs && this._stride > 1) {
            this._stride -= 1;
        }
    }

    reset() {
        this._stride = 1;
        this._ticks = 0;
    }

    shouldSkip() {
        const skip = this._stride > 1 && (this._ticks % this._stride) !== 0;
        this._ticks += 1;
        return skip;
    }
}

export class AdaptiveCooldownController {
    constructor({ cooldownFrames = 2, maxCostMs = 5 } = {}) {
        this._cooldownFrames = cooldownFrames;
        this._maxCostMs = maxCostMs;
        this._remaining = 0;
    }

    reportCost(costMs) {
        if (costMs > this._maxCostMs) this._remaining = this._cooldownFrames;
    }

    reset() {
        this._remaining = 0;
    }

    shouldRun() {
        if (this._remaining <= 0) return true;
        this._remaining -= 1;
        return false;
    }
}

export class SnapEngine {
    constructor() {
        this._refs = [];
        this._distributeCooldown = new AdaptiveCooldownController({
            cooldownFrames: DISTRIBUTE_COOLDOWN_FRAMES,
            maxCostMs: DISTRIBUTE_MAX_COST_MS,
        });
    }

    setMovingBounds(movingKeys, allItems) {
        const moving = new Set(movingKeys);
        this._refs = [];
        for (const item of allItems) {
            if (!item || moving.has(item.key)) continue;
            this._refs.push(Bound.from(item));
        }
        this._distributeCooldown.reset();
    }

    clear() {
        this._refs = [];
        this._distributeCooldown.reset();
    }

    _closestDistances(bound, other, threshold) {
        const bc = bound.center, oc = other.center;
        const xDists = [
            oc[0] - bc[0],         // center to center
            other.minX - bc[0],    // left to center
            other.maxX - bc[0],    // right to center
            other.minX - bound.minX,
            other.maxX - bound.minX,
            other.minX - bound.maxX,
            other.maxX - bound.maxX,
            oc[0] - bound.maxX,
            oc[0] - bound.minX,
        ];
        const yDists = [
            oc[1] - bc[1],
            other.minY - bc[1],
            other.maxY - bc[1],
            other.minY - bound.minY,
            other.maxY - bound.minY,
            other.minY - bound.maxY,
            other.maxY - bound.maxY,
            oc[1] - bound.maxY,
            oc[1] - bound.minY,
        ];
        const xAbs = xDists.map(Math.abs);
        const yAbs = yDists.map(Math.abs);
        const minX = Math.min(...xAbs);
        const minY = Math.min(...yAbs);
        return {
            horiz: minX <= threshold ? {
                distance: xDists[xAbs.indexOf(minX)],
                indices: xAbs.reduce((acc, v, i) => (almostEqual(v, minX) ? [...acc, i] : acc), []),
            } : null,
            vert: minY <= threshold ? {
                distance: yDists[yAbs.indexOf(minY)],
                indices: yAbs.reduce((acc, v, i) => (almostEqual(v, minY) ? [...acc, i] : acc), []),
            } : null,
        };
    }

    _distributeHorizontally(rst, bound, threshold) {
        const boxes = this._refs.filter(box => box.isHorizontalCross(bound)).sort((a, b) => a.center[0] - b.center[0]);
        let min = Infinity;
        let aveDis = Number.MAX_SAFE_INTEGER;
        let best = null;

        for (let i = 0; i < boxes.length; i++) {
            for (let j = i + 1; j < boxes.length; j++) {
                let lb = boxes[i], rb = boxes[j];
                if (!lb.isHorizontalCross(rb) || lb.isIntersectWithBound(rb)) continue;
                let switched = false;
                if (rb.maxX < lb.minX) { [lb, rb] = [rb, lb]; switched = true; }

                const tryCenter = (centerX) => {
                    const dif = Math.abs(bound.center[0] - centerX);
                    const curAve = (Math.abs(lb.center[0] - bound.center[0]) + Math.abs(rb.center[0] - bound.center[0])) / 2;
                    if (dif <= threshold && (dif < min || (almostEqual(dif, min) && curAve < aveDis))) {
                        min = dif;
                        aveDis = curAve;
                        rst.dx = centerX - bound.center[0];
                        const ys = [lb.minY, lb.maxY, rb.minY, rb.maxY].sort((a, b) => a - b);
                        const y = (ys[1] + ys[2]) / 2;
                        const xs = [centerX - bound.w / 2, centerX + bound.w / 2, rb.minX, rb.maxX, lb.minX, lb.maxX].sort((a, b) => a - b);
                        best = {
                            leftIdx: switched ? j : i,
                            rightIdx: switched ? i : j,
                            spacing: xs[2] - xs[1],
                            gaps: [
                                { axis: 'x', from: xs[1], to: xs[2], pos: y, dist: xs[2] - xs[1] },
                                { axis: 'x', from: xs[3], to: xs[4], pos: y, dist: xs[4] - xs[3] },
                            ],
                        };
                    }
                };
                if (lb.horizontalDistance(rb) > bound.w) tryCenter((lb.maxX + rb.minX) / 2);
                tryCenter(lb.minX - (rb.minX - lb.maxX) - bound.w / 2);
                tryCenter(rb.minX - lb.maxX + rb.maxX + bound.w / 2);
            }
        }
        return best ? best.gaps : [];
    }

    _distributeVertically(rst, bound, threshold) {
        const boxes = this._refs.filter(box => box.isVerticalCross(bound)).sort((a, b) => a.center[1] - b.center[1]);
        let min = Infinity;
        let aveDis = Number.MAX_SAFE_INTEGER;
        let best = null;

        for (let i = 0; i < boxes.length; i++) {
            for (let j = i + 1; j < boxes.length; j++) {
                let ub = boxes[i], db = boxes[j];
                if (!ub.isVerticalCross(db) || ub.isIntersectWithBound(db)) continue;
                let switched = false;
                if (db.maxY < ub.minY) { [ub, db] = [db, ub]; switched = true; }

                const tryCenter = (centerY) => {
                    const dif = Math.abs(bound.center[1] - centerY);
                    const curAve = (Math.abs(ub.center[1] - bound.center[1]) + Math.abs(db.center[1] - bound.center[1])) / 2;
                    if (dif <= threshold && (dif < min || (almostEqual(dif, min) && curAve < aveDis))) {
                        min = dif;
                        aveDis = curAve;
                        rst.dy = centerY - bound.center[1];
                        const xs = [ub.minX, ub.maxX, db.minX, db.maxX].sort((a, b) => a - b);
                        const x = (xs[1] + xs[2]) / 2;
                        const ys = [centerY - bound.h / 2, centerY + bound.h / 2, db.minY, db.maxY, ub.minY, ub.maxY].sort((a, b) => a - b);
                        best = {
                            upperIdx: switched ? j : i,
                            lowerIdx: switched ? i : j,
                            spacing: ys[2] - ys[1],
                            gaps: [
                                { axis: 'y', from: ys[1], to: ys[2], pos: x, dist: ys[2] - ys[1] },
                                { axis: 'y', from: ys[3], to: ys[4], pos: x, dist: ys[4] - ys[3] },
                            ],
                        };
                    }
                };
                if (ub.verticalDistance(db) > bound.h) tryCenter((ub.maxY + db.minY) / 2);
                tryCenter(ub.minY - (db.minY - ub.maxY) - bound.h / 2);
                tryCenter(db.minY - ub.maxY + db.maxY + bound.h / 2);
            }
        }
        return best ? best.gaps : [];
    }

    align(movingBound, zoom = 1) {
        const b = Bound.from(movingBound);
        const safeZoom = Math.max(0.05, Number(zoom) || 1);
        const threshold = ALIGN_THRESHOLD / safeZoom;
        const rst = { dx: 0, dy: 0 };
        let bestXRef = null, bestXDist = null;
        let bestYRef = null, bestYDist = null;

        for (const other of this._refs) {
            const dist = this._closestDistances(b, other, threshold);
            if (dist.horiz && (!bestXDist || Math.abs(dist.horiz.distance) < Math.abs(rst.dx))) {
                rst.dx = dist.horiz.distance;
                bestXRef = other;
                bestXDist = dist.horiz;
            }
            if (dist.vert && (!bestYDist || Math.abs(dist.vert.distance) < Math.abs(rst.dy))) {
                rst.dy = dist.vert.distance;
                bestYRef = other;
                bestYDist = dist.vert;
            }
        }

        const guides = [];
        if (bestXRef && bestXDist) {
            const positions = [
                bestXRef.center[0], bestXRef.minX, bestXRef.maxX,
                b.minX + rst.dx, b.minX + rst.dx,
                b.maxX + rst.dx, b.maxX + rst.dx,
                bestXRef.center[0], bestXRef.center[0],
            ];
            const top = Math.min(b.minY + rst.dy, bestXRef.minY);
            const bottom = Math.max(b.maxY + rst.dy, bestXRef.maxY);
            const seen = new Set();
            for (const idx of bestXDist.indices) {
                const pos = Math.round(positions[idx] * 10) / 10;
                if (seen.has(pos)) continue;
                seen.add(pos);
                guides.push({ axis: 'x', pos, from: top, to: bottom });
            }
        }
        if (bestYRef && bestYDist) {
            const positions = [
                bestYRef.center[1], bestYRef.minY, bestYRef.maxY,
                b.minY + rst.dy, b.minY + rst.dy,
                b.maxY + rst.dy, b.maxY + rst.dy,
                bestYRef.center[1], bestYRef.center[1],
            ];
            const left = Math.min(b.minX + rst.dx, bestYRef.minX);
            const right = Math.max(b.maxX + rst.dx, bestYRef.maxX);
            const seen = new Set();
            for (const idx of bestYDist.indices) {
                const pos = Math.round(positions[idx] * 10) / 10;
                if (seen.has(pos)) continue;
                seen.add(pos);
                guides.push({ axis: 'y', pos, from: left, to: right });
            }
        }

        let gaps = [];
        if (this._refs.length <= DISTRIBUTE_MAX_CANDIDATES && this._distributeCooldown.shouldRun()) {
            const t0 = typeof performance !== 'undefined' ? performance.now() : Date.now();
            if (rst.dx === 0) gaps.push(...this._distributeHorizontally(rst, b, threshold));
            if (rst.dy === 0) gaps.push(...this._distributeVertically(rst, b, threshold));
            const elapsed = (typeof performance !== 'undefined' ? performance.now() : Date.now()) - t0;
            this._distributeCooldown.reportCost(elapsed);
        }

        return { dx: rst.dx, dy: rst.dy, guides, gaps };
    }
}

export function alignItems(items, op) {
    if (!Array.isArray(items) || items.length < 2) return [];
    const minX = Math.min(...items.map(n => n.x));
    const maxX = Math.max(...items.map(n => n.x + n.w));
    const minY = Math.min(...items.map(n => n.y));
    const maxY = Math.max(...items.map(n => n.y + n.h));
    const midX = (minX + maxX) / 2;
    const midY = (minY + maxY) / 2;

    return items.map(n => {
        if (op === 'left') return { key: n.key, x: Math.round(minX), y: n.y };
        if (op === 'center') return { key: n.key, x: Math.round(midX - n.w / 2), y: n.y };
        if (op === 'right') return { key: n.key, x: Math.round(maxX - n.w), y: n.y };
        if (op === 'top') return { key: n.key, x: n.x, y: Math.round(minY) };
        if (op === 'middle') return { key: n.key, x: n.x, y: Math.round(midY - n.h / 2) };
        if (op === 'bottom') return { key: n.key, x: n.x, y: Math.round(maxY - n.h) };
        return { key: n.key, x: n.x, y: n.y };
    });
}

export function distributeItems(items, axis = 'h') {
    if (!Array.isArray(items) || items.length < 3) return [];
    if (axis === 'h') {
        const sorted = [...items].sort((a, b) => a.x - b.x || a.y - b.y);
        const first = sorted[0], last = sorted[sorted.length - 1];
        const totalSpan = (last.x + last.w) - first.x;
        const sumW = sorted.reduce((acc, n) => acc + n.w, 0);
        const gap = (totalSpan - sumW) / (sorted.length - 1);
        let curX = first.x;
        return sorted.map((n, idx) => {
            const x = idx === 0 ? first.x : (idx === sorted.length - 1 ? last.x : Math.round(curX));
            curX += n.w + gap;
            return { key: n.key, x, y: n.y };
        });
    }
    const sorted = [...items].sort((a, b) => a.y - b.y || a.x - b.x);
    const first = sorted[0], last = sorted[sorted.length - 1];
    const totalSpan = (last.y + last.h) - first.y;
    const sumH = sorted.reduce((acc, n) => acc + n.h, 0);
    const gap = (totalSpan - sumH) / (sorted.length - 1);
    let curY = first.y;
    return sorted.map((n, idx) => {
        const y = idx === 0 ? first.y : (idx === sorted.length - 1 ? last.y : Math.round(curY));
        curY += n.h + gap;
        return { key: n.key, x: n.x, y };
    });
}
