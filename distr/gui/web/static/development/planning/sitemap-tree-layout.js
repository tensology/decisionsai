// Ported from AFFiNE BlockSuite (MIT License):
// blocksuite/affine/gfx/mindmap/src/view/layout.ts
// Recursive subtree-height-aware hierarchical sitemap tree layout with branch collapse.

export const TREE_VERTICAL_SPACING = 36;
export const TREE_HORIZONTAL_SPACING = 100;
export const TREE_FIRST_LEVEL_SPACING = 140;

function nodeHeight(node) {
    if (node.h) return node.h;
    if (node.lane === 'guidance') return 96;
    if (node.kind === 'endpoint' || node.lane === 'ajax' || node.quiet) return 56;
    return 168;
}

function nodeWidth(node) {
    return node.w || 200;
}

export function buildSitemapTree(model) {
    const nodes = model?.nodes || [];
    const edges = model?.edges || [];
    const byKey = new Map(nodes.map(n => [n.key, n]));
    const childrenMap = new Map(nodes.map(n => [n.key, []]));
    const indegree = new Map(nodes.map(n => [n.key, 0]));

    // Prefer explicit parent URL hierarchy edges first, then non-chrome link edges
    const sortedEdges = [...edges]
        .filter(e => !e.chrome && e.from && e.to && e.from !== e.to && byKey.has(e.from) && byKey.has(e.to))
        .sort((a, b) => Number(b.kind === 'parent') - Number(a.kind === 'parent'));

    const assignedParent = new Set();
    for (const e of sortedEdges) {
        if (assignedParent.has(e.to)) continue;
        // Break immediate cycles via reachability check from e.to to e.from
        const stack = [e.to];
        const visited = new Set();
        let createsCycle = false;
        while (stack.length) {
            const cur = stack.pop();
            if (cur === e.from) { createsCycle = true; break; }
            if (visited.has(cur)) continue;
            visited.add(cur);
            for (const ch of childrenMap.get(cur) || []) stack.push(ch);
        }
        if (createsCycle) continue;
        childrenMap.get(e.from).push(e.to);
        assignedParent.add(e.to);
        indegree.set(e.to, (indegree.get(e.to) || 0) + 1);
    }

    const roots = nodes
        .filter(n => !assignedParent.has(n.key))
        .sort((a, b) => {
            const aHome = a.route === '/' ? 0 : 1;
            const bHome = b.route === '/' ? 0 : 1;
            if (aHome !== bHome) return aHome - bHome;
            const aOut = (childrenMap.get(a.key) || []).length;
            const bOut = (childrenMap.get(b.key) || []).length;
            if (aOut !== bOut) return bOut - aOut;
            return (a.label || '').localeCompare(b.label || '') || a.key.localeCompare(b.key);
        });

    const buildNode = (key) => {
        const node = byKey.get(key);
        const kids = (childrenMap.get(key) || [])
            .map(buildNode)
            .sort((a, b) => (a.node.label || '').localeCompare(b.node.label || '') || a.node.key.localeCompare(b.node.key));
        return { node, children: kids };
    };

    const forest = roots.map(r => buildNode(r.key));
    const connected = forest.filter(t => t.children.length > 0);
    const detached = forest.filter(t => t.children.length === 0);
    return { forest, connected, detached, childrenMap };
}

function countDescendants(tree) {
    let total = 0;
    for (const child of tree.children) {
        total += 1 + countDescendants(child);
    }
    return total;
}

function measureTree(tree, collapsed, depth = 0, explicitChildren = null) {
    const w = nodeWidth(tree.node);
    const h = nodeHeight(tree.node);
    const isCollapsed = collapsed.has(tree.node.key);
    const rawChildren = explicitChildren ?? tree.children;
    const childSizes = [];
    let boundW = w;
    let boundH = h;

    if (rawChildren.length && !isCollapsed) {
        let maxChildW = 0;
        let totalChildH = 0;
        for (const child of rawChildren) {
            const size = measureTree(child, collapsed, depth + 1);
            childSizes.push(size);
            maxChildW = Math.max(maxChildW, size.bound.w);
            totalChildH += (totalChildH > 0 ? TREE_VERTICAL_SPACING : 0) + size.bound.h;
        }
        const hGap = depth === 0 ? TREE_FIRST_LEVEL_SPACING : TREE_HORIZONTAL_SPACING;
        boundW += hGap + maxChildW;
        boundH = Math.max(boundH, totalChildH);
    }

    return {
        tree,
        node: tree.node,
        w,
        h,
        collapsed: isCollapsed,
        bound: { w: boundW, h: boundH },
        children: childSizes,
    };
}

function placeSubtree(measured, direction, x, y, depth = 0, gapX = TREE_HORIZONTAL_SPACING, firstGapX = TREE_FIRST_LEVEL_SPACING, gapY = TREE_VERTICAL_SPACING) {
    measured.node.x = Math.round(x);
    measured.node.y = Math.round(y);
    measured.node.w = measured.w;
    measured.node.h = measured.h;

    if (measured.collapsed || !measured.children.length) return;
    const hStep = depth === 0 ? firstGapX : gapX;
    const childrenHeight = measured.children.reduce((acc, c, i) => acc + c.bound.h + (i > 0 ? gapY : 0), 0);
    let currentY = y + (measured.h - childrenHeight) / 2;

    for (const child of measured.children) {
        const childX = direction === 'left' ? x - hStep - child.w : x + measured.w + hStep;
        const childY = currentY + (child.bound.h - child.h) / 2;
        placeSubtree(child, direction, childX, childY, depth + 1, gapX, firstGapX, gapY);
        currentY += child.bound.h + gapY;
    }
}

export function layoutSitemapTree(model, { direction = 'right', collapsed = new Set(), gapX = TREE_HORIZONTAL_SPACING, gapY = TREE_VERTICAL_SPACING } = {}) {
    const { forest, connected, detached } = buildSitemapTree(model);
    const hiddenKeys = new Set();
    const collapsedCounts = new Map();
    const childCounts = new Map();

    const markVisibility = (tree, hidden = false) => {
        const desc = countDescendants(tree);
        childCounts.set(tree.node.key, tree.children.length);
        if (hidden) hiddenKeys.add(tree.node.key);
        const nextHidden = hidden || collapsed.has(tree.node.key);
        if (!hidden && collapsed.has(tree.node.key) && desc > 0) {
            collapsedCounts.set(tree.node.key, desc);
        }
        for (const child of tree.children) markVisibility(child, nextHidden);
    };
    for (const tree of forest) markVisibility(tree, false);

    const treesToStack = connected.length ? connected : forest;
    let curY = 0;

    for (const tree of treesToStack) {
        if (direction === 'balance' && tree.children.length >= 2) {
            const leftKids = [];
            const rightKids = [];
            tree.children.forEach((child, i) => (i % 2 === 0 ? rightKids : leftKids).push(child));
            const leftMeasured = measureTree(tree, collapsed, 0, leftKids);
            const rightMeasured = measureTree(tree, collapsed, 0, rightKids);
            const blockH = Math.max(leftMeasured.bound.h, rightMeasured.bound.h);
            const rootX = leftMeasured.bound.w - leftMeasured.w;
            const rootY = curY + (blockH - leftMeasured.h) / 2;
            placeSubtree(leftMeasured, 'left', rootX, rootY, 0, gapX, TREE_FIRST_LEVEL_SPACING, gapY);
            placeSubtree(rightMeasured, 'right', rootX, rootY, 0, gapX, TREE_FIRST_LEVEL_SPACING, gapY);
            curY += blockH + gapY * 2;
        } else {
            const measured = measureTree(tree, collapsed, 0);
            const dir = direction === 'left' ? 'left' : 'right';
            const rootX = dir === 'left' ? measured.bound.w - measured.w : 0;
            const rootY = curY + (measured.bound.h - measured.h) / 2;
            placeSubtree(measured, dir, rootX, rootY, 0, gapX, TREE_FIRST_LEVEL_SPACING, gapY);
            curY += measured.bound.h + gapY * 2;
        }
    }

    if (connected.length && detached.length) {
        const cols = Math.max(2, Math.min(6, Math.ceil(Math.sqrt(detached.length * 1.4))));
        const stepX = 200 + 48;
        let rowY = curY + 24;
        for (let i = 0; i < detached.length; i += cols) {
            const slice = detached.slice(i, i + cols);
            let rowH = 0;
            slice.forEach((tree, col) => {
                const n = tree.node;
                n.x = col * stepX;
                n.y = rowY;
                n.w = nodeWidth(n);
                n.h = nodeHeight(n);
                rowH = Math.max(rowH, n.h);
            });
            rowY += rowH + gapY;
        }
    }

    // Normalize coordinates so minX >= 0, minY >= 0
    const visibleNodes = (model?.nodes || []).filter(n => !hiddenKeys.has(n.key));
    let minX = Infinity, minY = Infinity, maxX = 200, maxY = 168;
    for (const n of visibleNodes) {
        minX = Math.min(minX, n.x);
        minY = Math.min(minY, n.y);
    }
    if (Number.isFinite(minX) && Number.isFinite(minY)) {
        const shiftX = minX < 0 ? -minX : 0;
        const shiftY = minY < 0 ? -minY : 0;
        for (const n of visibleNodes) {
            n.x += shiftX;
            n.y += shiftY;
            maxX = Math.max(maxX, n.x + n.w);
            maxY = Math.max(maxY, n.y + n.h);
        }
    }

    return {
        lanes: [],
        width: Math.max(200, maxX),
        height: Math.max(168, maxY),
        cols: 0,
        large: false,
        strip: false,
        focus: 'tree',
        hiddenKeys,
        collapsedCounts,
        childCounts,
    };
}

/**
 * Find the closest spatial neighbor node in an arrow-key direction ('ArrowLeft'|'ArrowRight'|'ArrowUp'|'ArrowDown').
 */
export function findSpatialNeighbor(current, nodes = [], direction = 'ArrowRight') {
    if (!current || !Array.isArray(nodes) || nodes.length < 2) return null;
    const cx = current.x + (current.w || 200) / 2;
    const cy = current.y + (current.h || 140) / 2;
    let best = null;
    let bestScore = Infinity;
    for (const candidate of nodes) {
        if (!candidate || candidate.key === current.key) continue;
        const nx = candidate.x + (candidate.w || 200) / 2;
        const ny = candidate.y + (candidate.h || 140) / 2;
        const dx = nx - cx;
        const dy = ny - cy;
        let primary = 0;
        let cross = 0;
        if (direction === 'ArrowRight') { if (dx <= 8) continue; primary = dx; cross = Math.abs(dy); }
        else if (direction === 'ArrowLeft') { if (dx >= -8) continue; primary = -dx; cross = Math.abs(dy); }
        else if (direction === 'ArrowDown') { if (dy <= 8) continue; primary = dy; cross = Math.abs(dx); }
        else if (direction === 'ArrowUp') { if (dy >= -8) continue; primary = -dy; cross = Math.abs(dx); }
        else continue;
        const score = primary + cross * 2.4;
        if (score < bestScore) {
            bestScore = score;
            best = candidate;
        }
    }
    return best;
}
