// Ported from AFFiNE BlockSuite (MIT License): framework/global/src/gfx/{model/bound.ts, model/vec.ts, math.ts}
// Pure 2D geometry primitives with zero runtime dependencies.

export const EPSILON = 1e-12;
export const MACHINE_EPSILON = 1.12e-16;

export function almostEqual(a, b, epsilon = 0.0001) {
    return Math.abs(a - b) < epsilon;
}

export function clamp(n, min, max) {
    return Math.max(min, max !== undefined ? Math.min(n, max) : n);
}

export function sign(n) {
    return n > 0 ? 1 : n < 0 ? -1 : 0;
}

export function toRadian(deg) {
    return (deg * Math.PI) / 180;
}

export const Vec = {
    add: (a, b) => [a[0] + b[0], a[1] + b[1]],
    sub: (a, b) => [a[0] - b[0], a[1] - b[1]],
    mul: (a, s) => [a[0] * s, a[1] * s],
    div: (a, s) => [a[0] / s, a[1] / s],
    cpr: (a, b) => a[0] * b[1] - b[0] * a[1],
    dpr: (a, b) => a[0] * b[0] + a[1] * b[1],
    len: (a) => Math.hypot(a[0], a[1]),
    len2: (a) => a[0] * a[0] + a[1] * a[1],
    dist: (a, b) => Math.hypot(a[1] - b[1], a[0] - b[0]),
    lrp: (a, b, t) => [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t],
    normalize(a) {
        const l = Math.hypot(a[0], a[1]);
        return l === 0 ? [0, 0] : [a[0] / l, a[1] / l];
    },
    nearestPointOnLineSegment(a, b, p, doClamp = true) {
        const ab = [b[0] - a[0], b[1] - a[1]];
        const len2 = ab[0] * ab[0] + ab[1] * ab[1];
        if (len2 === 0) return [a[0], a[1]];
        let t = ((p[0] - a[0]) * ab[0] + (p[1] - a[1]) * ab[1]) / len2;
        if (doClamp) t = clamp(t, 0, 1);
        return [a[0] + ab[0] * t, a[1] + ab[1] * t];
    },
    distanceToLineSegment(a, b, p, doClamp = true) {
        return Vec.dist(p, Vec.nearestPointOnLineSegment(a, b, p, doClamp));
    },
    rot(a, rad) {
        const c = Math.cos(rad), s = Math.sin(rad);
        return [a[0] * c - a[1] * s, a[0] * s + a[1] * c];
    },
    rotWith(p, center, rad) {
        return Vec.add(center, Vec.rot(Vec.sub(p, center), rad));
    },
};

export function snapPointToAngle(origin, point, stepDegrees = 15) {
    const dx = point[0] - origin[0];
    const dy = point[1] - origin[1];
    const radius = Math.hypot(dx, dy);
    if (radius === 0) return [point[0], point[1]];
    const step = toRadian(stepDegrees);
    const snapped = Math.round(Math.atan2(dy, dx) / step) * step;
    return [origin[0] + radius * Math.cos(snapped), origin[1] + radius * Math.sin(snapped)];
}

export function lineIntersects(sp, ep, sp2, ep2, infinite = false) {
    const v1 = Vec.sub(ep, sp);
    const v2 = Vec.sub(ep2, sp2);
    const cross = Vec.cpr(v1, v2);
    if (almostEqual(cross, 0, MACHINE_EPSILON)) return null;
    const d = Vec.sub(sp, sp2);
    let u1 = Vec.cpr(v2, d) / cross;
    const u2 = Vec.cpr(v1, d) / cross;
    const uMin = -EPSILON, uMax = 1 + EPSILON;
    if (infinite || (uMin < u1 && u1 < uMax && uMin < u2 && u2 < uMax)) {
        if (!infinite) u1 = clamp(u1, 0, 1);
        return Vec.lrp(sp, ep, u1);
    }
    return null;
}

export function linePolygonIntersects(sp, ep, points) {
    const result = [];
    for (let i = 0; i < points.length; i++) {
        const p = points[i];
        const p2 = points[(i + 1) % points.length];
        const rst = lineIntersects(sp, ep, p, p2);
        if (rst) result.push(rst);
    }
    return result.length ? result : null;
}

export function isOverlap(line1, line2, axis, strict = true) {
    const less = strict ? (a, b) => a < b : (a, b) => a <= b;
    return !(
        less(Math.max(line1[0][axis], line1[1][axis]), Math.min(line2[0][axis], line2[1][axis])) ||
        less(Math.max(line2[0][axis], line2[1][axis]), Math.min(line1[0][axis], line1[1][axis]))
    );
}

export function intersects(a, b) {
    return a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
}

export class Bound {
    constructor(x = 0, y = 0, w = 0, h = 0) {
        this.x = Number(x) || 0;
        this.y = Number(y) || 0;
        this.w = Number(w) || 0;
        this.h = Number(h) || 0;
    }

    get minX() { return this.x; }
    get maxX() { return this.x + this.w; }
    get minY() { return this.y; }
    get maxY() { return this.y + this.h; }
    get left() { return this.x; }
    get right() { return this.x + this.w; }
    get top() { return this.y; }
    get bottom() { return this.y + this.h; }
    get center() { return [this.x + this.w / 2, this.y + this.h / 2]; }
    get tl() { return [this.x, this.y]; }
    get tr() { return [this.x + this.w, this.y]; }
    get bl() { return [this.x, this.y + this.h]; }
    get br() { return [this.x + this.w, this.y + this.h]; }
    get points() { return [this.tl, this.tr, this.br, this.bl]; }
    get midPoints() {
        return [
            [this.x + this.w / 2, this.y],
            [this.x + this.w, this.y + this.h / 2],
            [this.x + this.w / 2, this.y + this.h],
            [this.x, this.y + this.h / 2],
        ];
    }
    get leftLine() { return [this.tl, this.bl]; }
    get rightLine() { return [this.tr, this.br]; }
    get upperLine() { return [this.tl, this.tr]; }
    get lowerLine() { return [this.bl, this.br]; }
    get horizontalLine() { return [[this.x, this.y + this.h / 2], [this.x + this.w, this.y + this.h / 2]]; }
    get verticalLine() { return [[this.x + this.w / 2, this.y], [this.x + this.w / 2, this.y + this.h]]; }

    static from(b) {
        return b instanceof Bound ? b.clone() : new Bound(b.x, b.y, b.w, b.h);
    }

    static fromPoints(points) {
        if (!points.length) return new Bound(0, 0, 1, 1);
        let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
        for (const [x, y] of points) {
            if (x < minX) minX = x;
            if (y < minY) minY = y;
            if (x > maxX) maxX = x;
            if (y > maxY) maxY = y;
        }
        return new Bound(minX, minY, maxX - minX, maxY - minY);
    }

    static union(bounds) {
        const list = bounds.filter(Boolean);
        if (!list.length) return null;
        let out = Bound.from(list[0]);
        for (let i = 1; i < list.length; i++) out = out.unite(list[i]);
        return out;
    }

    clone() { return new Bound(this.x, this.y, this.w, this.h); }

    expand(left, top, right, bottom) {
        if (Array.isArray(left)) {
            const [px, py] = left;
            return new Bound(this.x - px, this.y - py, this.w + px * 2, this.h + py * 2);
        }
        const t = top ?? left;
        const r = right ?? left;
        const b = bottom ?? t;
        return new Bound(this.x - left, this.y - t, this.w + left + r, this.h + t + b);
    }

    moveDelta(dx, dy) { return new Bound(this.x + dx, this.y + dy, this.w, this.h); }

    include([x, y]) {
        const x1 = Math.min(this.x, x), y1 = Math.min(this.y, y);
        const x2 = Math.max(this.maxX, x), y2 = Math.max(this.maxY, y);
        return new Bound(x1, y1, x2 - x1, y2 - y1);
    }

    unite(other) {
        const x1 = Math.min(this.x, other.x), y1 = Math.min(this.y, other.y);
        const x2 = Math.max(this.maxX, other.maxX), y2 = Math.max(this.maxY, other.maxY);
        return new Bound(x1, y1, x2 - x1, y2 - y1);
    }

    contains(other) {
        return other.x >= this.x && other.y >= this.y && other.maxX <= this.maxX && other.maxY <= this.maxY;
    }

    containsPoint([x, y]) {
        return x >= this.minX && x <= this.maxX && y >= this.minY && y <= this.maxY;
    }

    isPointInBound([x, y], tolerance = 0.01) {
        return x > this.minX + tolerance && x < this.maxX - tolerance && y > this.minY + tolerance && y < this.maxY - tolerance;
    }

    intersects(other) {
        return intersects(this, other);
    }

    isOverlapWithBound(other, epsilon = EPSILON) {
        return (
            other.maxX > this.minX - epsilon &&
            other.maxY > this.minY - epsilon &&
            other.minX < this.maxX + epsilon &&
            other.minY < this.maxY + epsilon
        );
    }

    isIntersectWithBound(other, epsilon = EPSILON) {
        return this.isOverlapWithBound(other, epsilon) && !this.contains(other) && !other.contains(this);
    }

    horizontalDistance(other) {
        return Math.min(Math.abs(this.minX - other.maxX), Math.abs(this.maxX - other.minX));
    }

    verticalDistance(other) {
        return Math.min(Math.abs(this.minY - other.maxY), Math.abs(this.maxY - other.minY));
    }

    isHorizontalCross(other) {
        return !(this.maxY < other.minY || this.minY > other.maxY);
    }

    isVerticalCross(other) {
        return !(this.maxX < other.minX || this.minX > other.maxX);
    }

    getVerticesAndMidpoints() {
        return [...this.points, ...this.midPoints];
    }
}
