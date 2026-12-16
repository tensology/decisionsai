// Ported from AFFiNE BlockSuite (MIT License):
// blocksuite/affine/gfx/connector/src/{connector-manager.ts, connector-snap.ts}
// Orthogonal A* path generation, curved connectors, and 15-degree Shift-snap.

import { AStarRunner } from './a-star.js';
import { Bound, Vec, almostEqual, isOverlap, lineIntersects, sign, snapPointToAngle } from './bound.js';

function downscalePrecision(point) {
    return [Number(point[0].toFixed(2)), Number(point[1].toFixed(2)), point[2] ?? 0];
}

function pushWithPriority(points, vecs, priority = 0) {
    for (const vec of vecs) points.push([vec[0], vec[1], priority]);
}

function pushLineIntersectsToPoints(points, aLine, bLine, priority = 0) {
    const rst = lineIntersects(aLine[0], aLine[1], bLine[0], bLine[1], true);
    if (rst) pushWithPriority(points, [rst], priority);
}

function pushOuterPoints(points, expandStartBound, expandEndBound, outerBound) {
    if (!expandStartBound || !expandEndBound || !outerBound) return;
    pushWithPriority(points, outerBound.getVerticesAndMidpoints());
    pushWithPriority(points, [outerBound.center], 2);
    for (const line of [
        expandStartBound.upperLine, expandStartBound.horizontalLine, expandStartBound.lowerLine,
        expandEndBound.upperLine, expandEndBound.horizontalLine, expandEndBound.lowerLine,
    ]) {
        pushLineIntersectsToPoints(points, line, outerBound.leftLine, 0);
        pushLineIntersectsToPoints(points, line, outerBound.rightLine, 0);
    }
    for (const line of [
        expandStartBound.leftLine, expandStartBound.verticalLine, expandStartBound.rightLine,
        expandEndBound.leftLine, expandEndBound.verticalLine, expandEndBound.rightLine,
    ]) {
        pushLineIntersectsToPoints(points, line, outerBound.upperLine, 0);
        pushLineIntersectsToPoints(points, line, outerBound.lowerLine, 0);
    }
}

function pushBoundMidPoint(points, bound1, bound2, expandBound1, expandBound2) {
    if (bound1.maxX < bound2.x) {
        const midX = (bound1.maxX + bound2.x) / 2;
        [
            expandBound1.horizontalLine, expandBound2.horizontalLine,
            expandBound1.upperLine, expandBound1.lowerLine,
            expandBound2.upperLine, expandBound2.lowerLine,
        ].forEach((line, index) => {
            pushLineIntersectsToPoints(points, line, [[midX, 0], [midX, 1]], index < 2 ? 6 : 3);
        });
    }
    if (bound1.maxY < bound2.y) {
        const midY = (bound1.maxY + bound2.y) / 2;
        [
            expandBound1.verticalLine, expandBound2.verticalLine,
            expandBound1.leftLine, expandBound1.rightLine,
            expandBound2.leftLine, expandBound2.rightLine,
        ].forEach((line, index) => {
            pushLineIntersectsToPoints(points, line, [[0, midY], [1, midY]], index < 2 ? 6 : 3);
        });
    }
}

function pushGapMidPoint(points, point, bound, bound2, expandBound, expandBound2) {
    if (almostEqual(point[1], bound.y, 0.02) || almostEqual(point[1], bound.maxY, 0.02)) {
        const rst = [bound.upperLine, bound.lowerLine, bound2.upperLine, bound2.lowerLine]
            .map(line => lineIntersects([point[0], point[1]], [point[0], point[1] + 1], line[0], line[1], true))
            .filter(Boolean)
            .sort((a, b) => a[1] - b[1]);
        if (rst.length >= 3) {
            const midPoint = Vec.lrp(rst[1], rst[2], 0.5);
            pushWithPriority(points, [midPoint], 6);
            for (const line of [expandBound.leftLine, expandBound.rightLine, expandBound2.leftLine, expandBound2.rightLine]) {
                pushLineIntersectsToPoints(points, [midPoint, [midPoint[0] + 1, midPoint[1]]], line, 0);
            }
        }
    } else {
        const rst = [bound.leftLine, bound.rightLine, bound2.leftLine, bound2.rightLine]
            .map(line => lineIntersects([point[0], point[1]], [point[0] + 1, point[1]], line[0], line[1], true))
            .filter(Boolean)
            .sort((a, b) => a[0] - b[0]);
        if (rst.length >= 3) {
            const midPoint = Vec.lrp(rst[1], rst[2], 0.5);
            pushWithPriority(points, [midPoint], 6);
            for (const line of [expandBound.upperLine, expandBound.lowerLine, expandBound2.upperLine, expandBound2.lowerLine]) {
                pushLineIntersectsToPoints(points, [midPoint, [midPoint[0], midPoint[1] + 1]], line, 0);
            }
        }
    }
}

function removeDuplicatePoints(rawPoints) {
    const points = rawPoints.map(downscalePrecision);
    points.sort((a, b) => a[0] - b[0]);
    for (let i = 1; i < points.length - 1; i++) {
        if (almostEqual(points[i][0], points[i - 1][0], 0.02)) points[i][0] = points[i - 1][0];
    }
    points.sort((a, b) => a[1] - b[1]);
    for (let i = 1; i < points.length - 1; i++) {
        if (almostEqual(points[i][1], points[i - 1][1], 0.02)) points[i][1] = points[i - 1][1];
    }
    points.sort((a, b) => (a[0] !== b[0] ? a[0] - b[0] : a[1] - b[1]));
    for (let i = 1; i < points.length; i++) {
        const cur = points[i], last = points[i - 1];
        if (almostEqual(cur[0], last[0], 0.02) && almostEqual(cur[1], last[1], 0.02)) {
            if (cur[2] <= last[2]) points.splice(i, 1);
            else points.splice(i - 1, 1);
            i--;
        }
    }
    return points;
}

function filterConnectablePoints(points, bounds) {
    return points.filter(pt => {
        for (const bound of bounds) {
            if (bound && bound.isPointInBound([pt[0], pt[1]])) return false;
        }
        return true;
    });
}

function computeOffset(startBound, endBound, defaultPad = 20) {
    const startOffset = [defaultPad, defaultPad, defaultPad, defaultPad];
    const endOffset = [defaultPad, defaultPad, defaultPad, defaultPad];
    if (!(startBound && endBound)) return [startOffset, endOffset];

    let overlap = isOverlap(startBound.upperLine, endBound.lowerLine, 0, false);
    if (overlap && startBound.upperLine[0][1] > endBound.lowerLine[0][1]) {
        const dist = Vec.distanceToLineSegment(startBound.upperLine[0], startBound.upperLine[1], endBound.lowerLine[0], false);
        startOffset[1] = Math.max(Math.min(dist / 2, startOffset[1]), 0);
    }
    overlap = isOverlap(startBound.rightLine, endBound.leftLine, 1, false);
    if (overlap && startBound.rightLine[0][0] < endBound.leftLine[0][0]) {
        const dist = Vec.distanceToLineSegment(startBound.rightLine[0], startBound.rightLine[1], endBound.leftLine[0], false);
        startOffset[2] = Math.max(Math.min(dist / 2, startOffset[2]), 0);
    }
    overlap = isOverlap(startBound.lowerLine, endBound.upperLine, 0, false);
    if (overlap && startBound.lowerLine[0][1] < endBound.upperLine[0][1]) {
        const dist = Vec.distanceToLineSegment(startBound.lowerLine[0], startBound.lowerLine[1], endBound.upperLine[0], false);
        startOffset[3] = Math.max(Math.min(dist / 2, startOffset[3]), 0);
    }

    const pair = (a, b) => {
        const m = Math.min(a, b);
        return m === 0 ? defaultPad : m;
    };
    startOffset[0] = endOffset[2] = pair(startOffset[0], endOffset[2]);
    startOffset[1] = endOffset[3] = pair(startOffset[1], endOffset[3]);
    startOffset[2] = endOffset[0] = pair(startOffset[2], endOffset[0]);
    startOffset[3] = endOffset[1] = pair(startOffset[3], endOffset[1]);
    return [startOffset, endOffset];
}

function getNextPoint(bound, point, offsetX = 10, offsetY = 10, offsetW = 10, offsetH = 10) {
    const result = [point[0], point[1]];
    if (almostEqual(bound.x, result[0], 0.5)) result[0] -= offsetX;
    else if (almostEqual(bound.y, result[1], 0.5)) result[1] -= offsetY;
    else if (almostEqual(bound.maxX, result[0], 0.5)) result[0] += offsetW;
    else if (almostEqual(bound.maxY, result[1], 0.5)) result[1] += offsetH;
    else {
        const dir = Vec.normalize(Vec.sub(result, bound.center));
        if (Math.abs(dir[0]) >= Math.abs(dir[1])) result[0] += (dir[0] >= 0 ? offsetW : -offsetX);
        else result[1] += (dir[1] >= 0 ? offsetH : -offsetY);
    }
    return result;
}

export function getDirectPath(startPoint, endPoint) {
    if (almostEqual(startPoint[0], endPoint[0], 0.02) || almostEqual(startPoint[1], endPoint[1], 0.02)) {
        return [[startPoint[0], startPoint[1]], [endPoint[0], endPoint[1]]];
    }
    return [
        [startPoint[0], startPoint[1]],
        [startPoint[0], endPoint[1]],
        [endPoint[0], endPoint[1]],
    ];
}

export function mergePath(points) {
    if (!points.length) return [];
    const result = [[points[0][0], points[0][1]]];
    for (let i = 1; i < points.length - 1; i++) {
        const cur = points[i], last = points[i - 1], next = points[i + 1];
        if (almostEqual(last[0], cur[0], 0.02) && almostEqual(cur[0], next[0], 0.02)) continue;
        if (almostEqual(last[1], cur[1], 0.02) && almostEqual(cur[1], next[1], 0.02)) continue;
        result.push([cur[0], cur[1]]);
    }
    result.push([points[points.length - 1][0], points[points.length - 1][1]]);
    return result;
}

export function computeBestPorts(a, b, { reciprocalOffset = 0 } = {}) {
    const cxA = a.x + a.w / 2, cyA = a.y + a.h / 2;
    const cxB = b.x + b.w / 2, cyB = b.y + b.h / 2;
    const dx = cxB - cxA, dy = cyB - cyA;
    const horizontal = Math.abs(dx) >= Math.abs(dy);
    let x1 = horizontal ? (dx >= 0 ? a.x + a.w : a.x) : cxA;
    let y1 = horizontal ? cyA : (dy >= 0 ? a.y + a.h : a.y);
    let x2 = horizontal ? (dx >= 0 ? b.x : b.x + b.w) : cxB;
    let y2 = horizontal ? cyB : (dy >= 0 ? b.y : b.y + b.h);
    if (reciprocalOffset) {
        if (horizontal) {
            const off = Math.sign(x2 - x1) * reciprocalOffset;
            y1 += off;
            y2 += off;
        } else {
            const off = Math.sign(y2 - y1) * reciprocalOffset;
            x1 += off;
            x2 += off;
        }
    }
    return { startPoint: [x1, y1], endPoint: [x2, y2], horizontal };
}

export function generateOrthogonalPath({
    startBound = null,
    endBound = null,
    startPoint,
    endPoint,
    obstacles = [],
    pad = 18,
} = {}) {
    const sb = startBound ? Bound.from(startBound) : null;
    const eb = endBound ? Bound.from(endBound) : null;
    const [startOffset, endOffset] = computeOffset(sb, eb, pad);
    const nextStart = sb ? getNextPoint(sb, startPoint, ...startOffset) : startPoint;
    const lastEnd = eb ? getNextPoint(eb, endPoint, ...endOffset) : endPoint;

    const expandStart = sb ? sb.expand(startOffset[0], startOffset[1], startOffset[2], startOffset[3]) : null;
    const expandEnd = eb ? eb.expand(endOffset[0], endOffset[1], endOffset[2], endOffset[3]) : null;

    if (sb && eb && sb.isPointInBound(endPoint) && eb.isPointInBound(startPoint)) {
        return getDirectPath(startPoint, endPoint);
    }
    if (sb && expandStart?.isPointInBound(endPoint, 0)) {
        return getDirectPath(startPoint, endPoint);
    }
    if (eb && expandEnd?.isPointInBound(startPoint, 0)) {
        return getDirectPath(startPoint, endPoint);
    }

    const startV3 = downscalePrecision(startPoint);
    const endV3 = downscalePrecision(endPoint);
    const nextStartV3 = downscalePrecision(nextStart);
    const lastEndV3 = downscalePrecision(lastEnd);

    const lineBound = Bound.fromPoints([startPoint, endPoint]);
    const rawSearchHull = Bound.union([
        lineBound,
        expandStart,
        expandEnd,
    ])?.expand(pad * 2) || lineBound.expand(pad * 2);

    const activeObstacles = [];
    const expandedObstacles = [];
    for (const rawObs of obstacles) {
        if (!rawObs) continue;
        const obs = Bound.from(rawObs);
        if (sb && almostEqual(obs.x, sb.x, 0.5) && almostEqual(obs.y, sb.y, 0.5) && almostEqual(obs.w, sb.w, 0.5)) continue;
        if (eb && almostEqual(obs.x, eb.x, 0.5) && almostEqual(obs.y, eb.y, 0.5) && almostEqual(obs.w, eb.w, 0.5)) continue;
        if (!obs.isOverlapWithBound(rawSearchHull)) continue;
        activeObstacles.push(obs);
        expandedObstacles.push(obs.expand(pad));
    }

    const points = [nextStartV3, lastEndV3];
    pushWithPriority(points, lineBound.getVerticesAndMidpoints());
    if (!sb || !eb) pushWithPriority(points, [lineBound.center], 3);
    const outerBound = expandStart && expandEnd ? expandStart.unite(expandEnd) : null;
    if (outerBound) pushOuterPoints(points, expandStart, expandEnd, outerBound);

    if (sb && eb && expandStart && expandEnd) {
        pushGapMidPoint(points, startV3, sb, eb, expandStart, expandEnd);
        pushGapMidPoint(points, endV3, eb, sb, expandEnd, expandStart);
        pushBoundMidPoint(points, sb, eb, expandStart, expandEnd);
        pushBoundMidPoint(points, eb, sb, expandEnd, expandStart);
    }
    if (expandStart) {
        pushWithPriority(points, expandStart.getVerticesAndMidpoints());
        pushWithPriority(points, expandStart.include(lastEnd).points);
    }
    if (expandEnd) {
        pushWithPriority(points, expandEnd.getVerticesAndMidpoints());
        pushWithPriority(points, expandEnd.include(nextStart).points);
    }
    // Add obstacle envelope vertices & cross-lines with start/end corridors so A* routes cleanly around intermediate cards
    for (let i = 0; i < expandedObstacles.length; i++) {
        const eo = expandedObstacles[i];
        pushWithPriority(points, eo.getVerticesAndMidpoints(), 1);
        for (const hLine of [eo.upperLine, eo.lowerLine]) {
            pushLineIntersectsToPoints(points, hLine, [nextStart, [nextStart[0], nextStart[1] + 1]], 1);
            pushLineIntersectsToPoints(points, hLine, [lastEnd, [lastEnd[0], lastEnd[1] + 1]], 1);
            if (outerBound) {
                pushLineIntersectsToPoints(points, hLine, outerBound.leftLine, 0);
                pushLineIntersectsToPoints(points, hLine, outerBound.rightLine, 0);
            }
        }
        for (const vLine of [eo.leftLine, eo.rightLine]) {
            pushLineIntersectsToPoints(points, vLine, [nextStart, [nextStart[0] + 1, nextStart[1]]], 1);
            pushLineIntersectsToPoints(points, vLine, [lastEnd, [lastEnd[0] + 1, lastEnd[1]]], 1);
            if (outerBound) {
                pushLineIntersectsToPoints(points, vLine, outerBound.upperLine, 0);
                pushLineIntersectsToPoints(points, vLine, outerBound.lowerLine, 0);
            }
        }
    }

    const deduped = removeDuplicatePoints(points);
    const findMatch = (pt) => deduped.find(item => almostEqual(item[0], pt[0], 0.02) && almostEqual(item[1], pt[1], 0.02));
    const spMatch = findMatch(nextStartV3) || nextStartV3;
    const epMatch = findMatch(lastEndV3) || lastEndV3;

    const innerFilters = [
        ...(expandStart ? [expandStart.expand(-1)] : []),
        ...(expandEnd ? [expandEnd.expand(-1)] : []),
        ...activeObstacles,
    ];
    const finalPoints = filterConnectablePoints(deduped, innerFilters);
    if (!finalPoints.includes(spMatch)) finalPoints.push(spMatch);
    if (!finalPoints.includes(epMatch)) finalPoints.push(epMatch);

    const blocks = [...activeObstacles];
    const expandBlocks = [...expandedObstacles];
    if (sb) blocks.push(sb.clone());
    if (eb) blocks.push(eb.clone());
    if (expandStart) expandBlocks.push(expandStart.clone());
    if (expandEnd) expandBlocks.push(expandEnd.clone());

    const runner = new AStarRunner(finalPoints, spMatch, epMatch, startV3, endV3, blocks, expandBlocks);
    runner.run();
    if (!runner.reached) {
        // Retry without expanded obstacle cushions before falling back
        const relaxed = new AStarRunner(finalPoints, spMatch, epMatch, startV3, endV3, blocks, []);
        relaxed.run();
        if (relaxed.reached) {
            const p = relaxed.path;
            if (!eb) p.pop();
            if (!sb) p.shift();
            return mergePath(p);
        }
        return mergePath([startPoint, nextStart, [nextStart[0], lastEnd[1]], lastEnd, endPoint]);
    }
    const path = runner.path;
    if (!eb) path.pop();
    if (!sb) path.shift();
    return mergePath(path);
}

export function pointsToRoundedSvgPath(points, radius = 8) {
    if (!points || points.length < 2) return '';
    if (points.length === 2 || radius <= 0) {
        return `M${points[0][0]},${points[0][1]}` + points.slice(1).map(([x, y]) => ` L${x},${y}`).join('');
    }
    const parts = [`M${points[0][0]},${points[0][1]}`];
    for (let i = 1; i < points.length - 1; i++) {
        const prev = points[i - 1], cur = points[i], next = points[i + 1];
        const v1 = [prev[0] - cur[0], prev[1] - cur[1]];
        const v2 = [next[0] - cur[0], next[1] - cur[1]];
        const l1 = Math.hypot(v1[0], v1[1]);
        const l2 = Math.hypot(v2[0], v2[1]);
        const r = Math.min(radius, l1 / 2, l2 / 2);
        if (r < 1 || l1 === 0 || l2 === 0) {
            parts.push(`L${cur[0]},${cur[1]}`);
            continue;
        }
        const pIn = [cur[0] + (v1[0] / l1) * r, cur[1] + (v1[1] / l1) * r];
        const pOut = [cur[0] + (v2[0] / l2) * r, cur[1] + (v2[1] / l2) * r];
        parts.push(`L${pIn[0].toFixed(1)},${pIn[1].toFixed(1)} Q${cur[0].toFixed(1)},${cur[1].toFixed(1)} ${pOut[0].toFixed(1)},${pOut[1].toFixed(1)}`);
    }
    const last = points[points.length - 1];
    parts.push(`L${last[0]},${last[1]}`);
    return parts.join(' ');
}

export function longestSegmentMidpoint(points) {
    if (!points || points.length < 2) return [0, 0];
    let bestLen = -1, mid = [(points[0][0] + points[1][0]) / 2, (points[0][1] + points[1][1]) / 2];
    for (let i = 0; i < points.length - 1; i++) {
        const a = points[i], b = points[i + 1];
        const l = Math.hypot(b[0] - a[0], b[1] - a[1]);
        if (l > bestLen) {
            bestLen = l;
            mid = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
        }
    }
    return mid;
}

export function generateCurvePath(x1, y1, x2, y2, horizontal = true) {
    const bend = Math.max(28, Math.abs(horizontal ? x2 - x1 : y2 - y1) * 0.45);
    const direction = Math.sign(horizontal ? x2 - x1 : y2 - y1) || 1;
    const dx = horizontal ? bend * direction : 0;
    const dy = horizontal ? 0 : bend * direction;
    return `M${x1},${y1} C${x1 + dx},${y1 + dy} ${x2 - dx},${y2 - dy} ${x2},${y2}`;
}

const SNAP_STEP_DEGREES = 15;
const DIAGONAL_TIE_TOLERANCE = 1e-6;
const DIAGONAL_TIE_BREAK = 0.05;

function diagonalTieOffsetX(dx, dy) {
    if (Math.abs(dx) <= DIAGONAL_TIE_TOLERANCE || Math.abs(Math.abs(dx) - Math.abs(dy)) > DIAGONAL_TIE_TOLERANCE) {
        return 0;
    }
    return sign(dx) * DIAGONAL_TIE_BREAK;
}

export function resolveConnectorDragPoint({ origin, point, shift }) {
    if (!shift || !origin) return { point, snapped: false };
    const snapped = snapPointToAngle(origin, point, SNAP_STEP_DEGREES);
    const offsetX = diagonalTieOffsetX(snapped[0] - origin[0], snapped[1] - origin[1]);
    return {
        point: offsetX === 0 ? snapped : [snapped[0] + offsetX, snapped[1]],
        snapped: true,
    };
}
