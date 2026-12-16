// Ported from AFFiNE BlockSuite (MIT License):
// blocksuite/framework/std/src/gfx/{grid.ts, raf-coalescer.ts}
// Spatial hash grid for fast viewport culling, marquee queries, and obstacle lookups.

import { Bound } from './bound.js';

export class SpatialGrid {
    constructor(cellSize = 600) {
        this.cellSize = Math.max(64, Number(cellSize) || 600);
        this._grids = new Map();
        this._itemToCells = new Map();
        this._bounds = new Map();
    }

    _cellIndex(val) {
        return Math.floor(val / this.cellSize);
    }

    _range(bound) {
        const b = Bound.from(bound);
        return [
            this._cellIndex(b.minX),
            this._cellIndex(b.maxX),
            this._cellIndex(b.minY),
            this._cellIndex(b.maxY),
        ];
    }

    insert(id, bound) {
        this.remove(id);
        const b = Bound.from(bound);
        this._bounds.set(id, b);
        const [minC, maxC, minR, maxR] = this._range(b);
        const cells = [];
        for (let c = minC; c <= maxC; c++) {
            for (let r = minR; r <= maxR; r++) {
                const key = `${c}|${r}`;
                let bucket = this._grids.get(key);
                if (!bucket) {
                    bucket = new Set();
                    this._grids.set(key, bucket);
                }
                bucket.add(id);
                cells.push(key);
            }
        }
        this._itemToCells.set(id, cells);
    }

    update(id, bound) {
        this.insert(id, bound);
    }

    remove(id) {
        const cells = this._itemToCells.get(id);
        if (cells) {
            for (const key of cells) {
                const bucket = this._grids.get(key);
                if (!bucket) continue;
                bucket.delete(id);
                if (!bucket.size) this._grids.delete(key);
            }
            this._itemToCells.delete(id);
        }
        this._bounds.delete(id);
    }

    clear() {
        this._grids.clear();
        this._itemToCells.clear();
        this._bounds.clear();
    }

    getBound(id) {
        return this._bounds.get(id) || null;
    }

    search(queryBound, { containsOnly = false } = {}) {
        const q = Bound.from(queryBound);
        const [minC, maxC, minR, maxR] = this._range(q);
        const seen = new Set();
        const matches = [];
        for (let c = minC; c <= maxC; c++) {
            for (let r = minR; r <= maxR; r++) {
                const bucket = this._grids.get(`${c}|${r}`);
                if (!bucket) continue;
                for (const id of bucket) {
                    if (seen.has(id)) continue;
                    seen.add(id);
                    const b = this._bounds.get(id);
                    if (!b) continue;
                    if (containsOnly ? q.contains(b) : q.isOverlapWithBound(b)) {
                        matches.push(id);
                    }
                }
            }
        }
        return matches;
    }
}

export function createRafCoalescer(apply) {
    const scheduleFrame = typeof requestAnimationFrame === 'function'
        ? requestAnimationFrame
        : (cb) => setTimeout(() => cb(Date.now()), 16);
    const cancelFrame = typeof cancelAnimationFrame === 'function'
        ? cancelAnimationFrame
        : (id) => clearTimeout(id);

    let pendingPayload;
    let hasPending = false;
    let rafId = null;

    const run = () => {
        rafId = null;
        if (!hasPending) return;
        const payload = pendingPayload;
        pendingPayload = undefined;
        hasPending = false;
        apply(payload);
    };

    return {
        schedule(payload) {
            pendingPayload = payload;
            hasPending = true;
            if (rafId !== null) return;
            rafId = scheduleFrame(run);
        },
        flush() {
            if (rafId !== null) cancelFrame(rafId);
            run();
        },
        cancel() {
            if (rafId !== null) {
                cancelFrame(rafId);
                rafId = null;
            }
            pendingPayload = undefined;
            hasPending = false;
        },
    };
}
