// Ported from AFFiNE BlockSuite (MIT License):
// blocksuite/affine/blocks/surface/src/utils/{priority-queue.ts, graph.ts, a-star.ts}
// Orthogonal A* shortest-path router minimizing turns and obstacle crossings.

import { almostEqual, isOverlap as _isOverlap, linePolygonIntersects } from './bound.js';

export class PriorityQueue {
    constructor(compare) {
        this.heap = [];
        this._compare = compare;
    }

    bubbleDown() {
        let index = 0;
        const length = this.heap.length;
        const element = this.heap[0];
        for (;;) {
            const leftIdx = 2 * index + 1;
            const rightIdx = 2 * index + 2;
            let swap = -1;
            if (leftIdx < length && this._compare(this.heap[leftIdx].priority, element.priority) < 0) {
                swap = leftIdx;
            }
            if (rightIdx < length) {
                const ref = swap === -1 ? element.priority : this.heap[leftIdx].priority;
                if (this._compare(this.heap[rightIdx].priority, ref) < 0) swap = rightIdx;
            }
            if (swap === -1) break;
            this.heap[index] = this.heap[swap];
            this.heap[swap] = element;
            index = swap;
        }
    }

    bubbleUp(index = this.heap.length - 1) {
        const element = this.heap[index];
        while (index > 0) {
            const parentIdx = Math.floor((index - 1) / 2);
            const parent = this.heap[parentIdx];
            if (this._compare(parent.priority, element.priority) <= 0) break;
            this.heap[parentIdx] = element;
            this.heap[index] = parent;
            index = parentIdx;
        }
    }

    dequeue() {
        const min = this.heap[0];
        const end = this.heap.pop();
        if (this.heap.length > 0 && end) {
            this.heap[0] = end;
            this.bubbleDown();
        }
        return min?.value ?? null;
    }

    empty() { return this.heap.length === 0; }

    enqueue(value, priority) {
        this.heap.push({ value, priority });
        this.bubbleUp();
    }
}

function lineSegmentsOverlap(line, line2) {
    if ([line[0][1], line[1][1], line2[0][1], line2[1][1]].every(y => almostEqual(y, line[0][1], 0.02))) {
        return _isOverlap(line, line2, 0);
    }
    if ([line[0][0], line[1][0], line2[0][0], line2[1][0]].every(x => almostEqual(x, line[0][0], 0.02))) {
        return _isOverlap(line, line2, 1);
    }
    return false;
}

function arrayAlmostEqual(a, b) {
    return almostEqual(a[0], b[0]) && almostEqual(a[1], b[1]);
}

export class Graph {
    constructor(points, blocks = [], expandedBlocks = [], excludedPoints = []) {
        this.points = points;
        this.blocks = blocks;
        this.expandedBlocks = expandedBlocks;
        this.excludedPoints = excludedPoints;
        this._xMap = new Map();
        this._yMap = new Map();
        for (const point of this.points) {
            const [x, y] = point;
            if (!this._xMap.has(x)) this._xMap.set(x, []);
            if (!this._yMap.has(y)) this._yMap.set(y, []);
            this._xMap.get(x).push(point);
            this._yMap.get(y).push(point);
        }
    }

    _canSkipBlock(point) {
        return this.excludedPoints.some(p => arrayAlmostEqual(point, p));
    }

    _isBlock(sp, ep) {
        return (
            this.blocks.some(block => {
                const rst = linePolygonIntersects(sp, ep, block.points);
                return (
                    rst?.length === 2 ||
                    block.isPointInBound(sp, 0) ||
                    block.isPointInBound(ep, 0) ||
                    [block.leftLine, block.upperLine, block.rightLine, block.lowerLine].some(line => lineSegmentsOverlap(line, [sp, ep]))
                );
            }) ||
            this.expandedBlocks.some(block => {
                const result = linePolygonIntersects(sp, ep, block.expand(-0.5).points);
                return result?.length === 2;
            })
        );
    }

    neighbors(curPoint) {
        const [x, y] = curPoint;
        const neighbors = new Set();
        const xPoints = this._xMap.get(x);
        if (xPoints) {
            let plusMin = Infinity, minusMin = Infinity, plusPoint, minusPoint;
            for (const point of xPoints) {
                if (arrayAlmostEqual(point, curPoint)) continue;
                const dif = point[1] - curPoint[1];
                if (dif > 0 && dif < plusMin) { plusMin = dif; plusPoint = point; }
                if (dif < 0 && -dif < minusMin) { minusMin = -dif; minusPoint = point; }
            }
            if (plusPoint && (this._canSkipBlock(plusPoint) || !this._isBlock(curPoint, plusPoint))) neighbors.add(plusPoint);
            if (minusPoint && (this._canSkipBlock(minusPoint) || !this._isBlock(curPoint, minusPoint))) neighbors.add(minusPoint);
        }
        const yPoints = this._yMap.get(y);
        if (yPoints) {
            let plusMin = Infinity, minusMin = Infinity, plusPoint, minusPoint;
            for (const point of yPoints) {
                if (arrayAlmostEqual(point, curPoint)) continue;
                const dif = point[0] - curPoint[0];
                if (dif > 0 && dif < plusMin) { plusMin = dif; plusPoint = point; }
                if (dif < 0 && -dif < minusMin) { minusMin = -dif; minusPoint = point; }
            }
            if (plusPoint && (this._canSkipBlock(plusPoint) || !this._isBlock(curPoint, plusPoint))) neighbors.add(plusPoint);
            if (minusPoint && (this._canSkipBlock(minusPoint) || !this._isBlock(curPoint, minusPoint))) neighbors.add(minusPoint);
        }
        return Array.from(neighbors);
    }
}

function manhattan(a, b) {
    return Math.abs(a[0] - b[0]) + Math.abs(a[1] - b[1]);
}

function comparePriority(a, b) {
    if (a[2] + 0.01 < b[2]) return -1;
    if (a[2] - 0.01 > b[2]) return 1;
    if (a[0] < b[0]) return -1;
    if (a[0] > b[0]) return 1;
    if (a[1] > b[1]) return -1;
    if (a[1] < b[1]) return 1;
    return 0;
}

function getDiagonalCount(a, last, last2) {
    if (!last2) return 0;
    if (almostEqual(a[0], last[0]) && almostEqual(a[0], last2[0])) return 0;
    if (almostEqual(a[1], last[1]) && almostEqual(a[1], last2[1])) return 0;
    return 1;
}

function pointAlmostEqual(a, b) {
    return almostEqual(a[0], b[0], 0.02) && almostEqual(a[1], b[1], 0.02);
}

function findAllMinimalIndices(data, isLess, isEqual) {
    let min = Infinity, indices = [];
    for (let i = 0; i < data.length; i++) {
        const cur = data[i];
        if (isLess(cur, min)) { min = cur; indices = [i]; }
        else if (isEqual(cur, min)) indices.push(i);
    }
    return indices;
}

function findAllMaximalIndices(data, isGreat, isEqual) {
    let max = -Infinity, indices = [];
    for (let i = 0; i < data.length; i++) {
        const cur = data[i];
        if (isGreat(cur, max)) { max = cur; indices = [i]; }
        else if (isEqual(cur, max)) indices.push(i);
    }
    return indices;
}

export class AStarRunner {
    constructor(points, sp, ep, originalSp, originalEp, blocks = [], expandBlocks = [], maxSteps = 4000) {
        this._cameFrom = new Map();
        this._complete = false;
        this._reached = false;
        this._costSoFar = new Map();
        this._current = null;
        this._diagonalCount = new Map();
        this._pointPriority = new Map();
        this._sp = sp;
        this._ep = ep;
        this._originalSp = originalSp;
        this._originalEp = originalEp;
        this._maxSteps = maxSteps;
        this._steps = 0;
        this._sp[2] = 0;
        this._ep[2] = 0;
        this._originalEp[2] = 0;
        this._graph = new Graph([...points], blocks, expandBlocks);
        this._init();
    }

    get complete() { return this._complete; }
    get reached() { return this._reached; }

    get path() {
        const result = [];
        let current = this._reached ? this._originalEp : this._current;
        const nextIndices = [0];
        const guard = new Set();
        while (current) {
            if (guard.has(current)) break;
            guard.add(current);
            result.unshift(current);
            const froms = this._cameFrom.get(current);
            if (!froms) return result;
            const index = nextIndices.shift();
            if (index === null || index === undefined || index < 0) break;
            nextIndices.push(froms.indexs[index]);
            current = froms.from[index];
        }
        return result;
    }

    _init() {
        this._cameFrom.set(this._sp, { from: [this._originalSp], indexs: [-1] });
        this._cameFrom.set(this._originalSp, { from: [], indexs: [] });
        this._costSoFar.set(this._sp, [0]);
        this._diagonalCount.set(this._sp, [0]);
        this._pointPriority.set(this._sp, [0]);
        this._frontier = new PriorityQueue(comparePriority);
        this._frontier.enqueue(this._sp, [0, 0, 0]);
    }

    _neighbors(cur) {
        const neighbors = this._graph.neighbors(cur);
        const cameFroms = this._cameFrom.get(cur);
        if (cameFroms) {
            for (const from of cameFroms.from) {
                const index = neighbors.findIndex(n => pointAlmostEqual(n, from));
                if (index >= 0) neighbors.splice(index, 1);
            }
        }
        if (cur === this._ep) neighbors.push(this._originalEp);
        return neighbors;
    }

    run() {
        while (!this._complete && this._steps < this._maxSteps) {
            this._steps += 1;
            this.step();
        }
        if (!this._complete) this._complete = true;
    }

    step() {
        if (this._complete) return;
        this._current = this._frontier.dequeue();
        const current = this._current;
        if (!current) {
            this._complete = true;
            return;
        }
        if (current === this._ep && pointAlmostEqual(this._ep, this._originalEp)) {
            this._originalEp = this._ep;
            this._reached = true;
            this._complete = true;
            return;
        }
        const neighbors = this._neighbors(current);
        for (let i = 0; i < neighbors.length; i++) {
            const next = neighbors[i];
            const curCosts = this._costSoFar.get(current);
            const curDiagonalCounts = this._diagonalCount.get(current);
            const curPointPriorities = this._pointPriority.get(current);
            const cameFroms = this._cameFrom.get(current);
            if (!curCosts || !curDiagonalCounts || !curPointPriorities || !cameFroms) continue;

            const newCosts = curCosts.map(co => co + manhattan(current, next));
            const newDiagonalCounts = curDiagonalCounts.map(
                (count, idx) => count + getDiagonalCount(next, current, cameFroms.from[idx])
            );
            if (next[2] === null || next[2] === undefined) continue;
            const newPointPriorities = curPointPriorities.map(p => p + next[2]);

            let index = 0;
            if (newCosts.length > 1) {
                const costsIndices = findAllMinimalIndices(newCosts, (a, b) => a + 0.01 < b, (a, b) => almostEqual(a, b, 0.02));
                if (costsIndices.length === 1) {
                    index = costsIndices[0];
                } else {
                    const diagVals = costsIndices.map(idx => newDiagonalCounts[idx]);
                    const diagIndices = findAllMinimalIndices(diagVals, (a, b) => a < b, (a, b) => a === b);
                    if (diagIndices.length === 1) {
                        index = costsIndices[diagIndices[0]];
                    } else {
                        const prioVals = diagIndices.map(idx => newPointPriorities[costsIndices[idx]]);
                        const prioIndices = findAllMaximalIndices(prioVals, (a, b) => a > b, (a, b) => a === b);
                        index = costsIndices[diagIndices[prioIndices[0]]];
                    }
                }
            }

            const shouldEnqueue = !this._costSoFar.has(next);
            const nextCosts = this._costSoFar.get(next) ?? [];
            const nextDiagonalCounts = this._diagonalCount.get(next) ?? [];
            const nextPointPriorities = this._pointPriority.get(next) ?? [];
            const nextCameFrom = this._cameFrom.get(next) ?? { from: [], indexs: [] };

            nextCosts.push(newCosts[index]);
            nextDiagonalCounts.push(newDiagonalCounts[index]);
            nextPointPriorities.push(newPointPriorities[index]);
            nextCameFrom.from.push(current);
            nextCameFrom.indexs.push(index);

            this._costSoFar.set(next, nextCosts);
            this._diagonalCount.set(next, nextDiagonalCounts);
            this._pointPriority.set(next, nextPointPriorities);
            this._cameFrom.set(next, nextCameFrom);

            const newPriority = [
                newDiagonalCounts[index],
                newPointPriorities[index],
                newCosts[index] + manhattan(next, this._ep),
            ];
            if (shouldEnqueue) {
                this._frontier.enqueue(next, newPriority);
            } else {
                const heapIndex = this._frontier.heap.findIndex(item => item.value === next);
                const old = this._frontier.heap[heapIndex];
                if (old) {
                    if (comparePriority(newPriority, old.priority) < 0) {
                        old.priority = newPriority;
                        this._frontier.bubbleUp(heapIndex);
                    }
                } else {
                    this._frontier.enqueue(next, newPriority);
                }
            }

            if (pointAlmostEqual(current, this._ep) && pointAlmostEqual(next, this._originalEp)) {
                this._originalEp = next;
                this._reached = true;
                this._complete = true;
                return;
            }
        }
    }
}
