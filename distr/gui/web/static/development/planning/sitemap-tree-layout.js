// Ported from AFFiNE BlockSuite (MIT License):
// blocksuite/affine/gfx/mindmap/src/view/layout.ts
// Recursive subtree-height-aware hierarchical sitemap tree layout with branch collapse.

export const TREE_VERTICAL_SPACING = 36;
export const TREE_HORIZONTAL_SPACING = 100;
export const TREE_FIRST_LEVEL_SPACING = 140;
export const NOTE_BLOCK_HEIGHT = 40;
export const SECTION_HEADER = 34;
export const SECTION_PAD = 14;
export const SECTION_GAP = 72;

function nodeBaseHeight(node) {
    if (Number.isFinite(node.cardH) && node.cardH > 0) return node.cardH;
    if (Number.isFinite(node.h) && node.h > 0 && !node.noteH) return node.h;
    if (node.lane === 'guidance') return 96;
    if (node.kind === 'endpoint' || node.lane === 'ajax' || node.quiet) return 56;
    return 168;
}

function nodeNoteHeight(node) {
    return node.note ? NOTE_BLOCK_HEIGHT : 0;
}

function nodeHeight(node) {
    return nodeBaseHeight(node) + nodeNoteHeight(node);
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
    const competingParents = new Map();

    const isStaffNode = (n) => {
        if (!n) return false;
        const route = String(n.route || '');
        const access = String(n.access || n.authZone || '');
        return sitemapBranch({ route, access }) === 'Administration' || n.lane === 'backend';
    };

    // Only explicit hierarchy edges can define parents; journey/navigation/link edges stay separate.
    const HIERARCHY_EDGE_KINDS = new Set(['user-parent', 'parent', 'nav', 'breadcrumb']);
    const edgePriority = (e) => {
        if (e.kind === 'user-parent') return 3;
        if (e.kind === 'nav' || e.kind === 'breadcrumb') return 2;
        return 1;
    };

    // Strict parentage order: explicit user-parent > verified nav/breadcrumb > scanned parent.
    const sortedEdges = [...edges]
        .filter(e => !e.chrome && (!e.journey || e.hierarchyParent) && e.from && e.to && e.from !== e.to && byKey.has(e.from) && byKey.has(e.to) && (HIERARCHY_EDGE_KINDS.has(e.kind) || e.hierarchyParent))
        .sort((a, b) => edgePriority(b) - edgePriority(a));

    const assignedParent = new Map();
    const assignParent = (fromKey, toKey, reason = 'edge') => {
        if (!fromKey || !toKey || fromKey === toKey) return false;
        const fromNode = byKey.get(fromKey);
        const toNode = byKey.get(toKey);
        if (!fromNode || !toNode) return false;
        // Keep staff/admin entry points separately rooted from public/customer pages.
        if (isStaffNode(toNode) !== isStaffNode(fromNode)) return false;
        if (assignedParent.has(toKey)) {
            if (assignedParent.get(toKey) !== fromKey && reason === 'edge') {
                const list = competingParents.get(toKey) || [];
                if (!list.includes(fromKey)) list.push(fromKey);
                competingParents.set(toKey, list);
            }
            return false;
        }
        // Break immediate cycles via reachability check from toKey to fromKey
        const stack = [toKey];
        const visited = new Set();
        while (stack.length) {
            const cur = stack.pop();
            if (cur === fromKey) return false;
            if (visited.has(cur)) continue;
            visited.add(cur);
            for (const ch of childrenMap.get(cur) || []) stack.push(ch);
        }
        childrenMap.get(fromKey).push(toKey);
        assignedParent.set(toKey, fromKey);
        indegree.set(toKey, (indegree.get(toKey) || 0) + 1);
        return true;
    };

    for (const e of sortedEdges) {
        assignParent(e.from, e.to, 'edge');
    }

    for (const n of nodes) {
        n.branch = sitemapBranch({ route: String(n.route || ''), access: String(n.access || n.authZone || '') });
    }

    // Secondary parentage when explicit hierarchy edges are absent:
    // 1. Canonical route-prefix parent (e.g. /shop/orders -> /shop/orders/:id, /blog -> /blog/:slug)
    // 2. Verified commerce/account journey pairs (Category -> Product, Basket -> Checkout, Profile -> Orders/Returns)
    // 3. Observed in-branch link edges (never crossing staff/public boundary or attaching to Home)
    const byNormRoute = new Map();
    for (const n of nodes) {
        const r = String(n.route || '').replace(/\/+$/, '') || (n.route ? '/' : '');
        if (r && !byNormRoute.has(r)) byNormRoute.set(r, n);
    }
    const routeParentCandidates = (route) => {
        const clean = String(route || '').replace(/\/+$/, '');
        if (!clean || clean === '/') return [];
        const parts = clean.split('/').filter(Boolean);
        const out = [];
        for (let i = parts.length - 1; i >= 1; i -= 1) {
            out.push('/' + parts.slice(0, i).join('/'));
        }
        return out;
    };
    const JOURNEY_PARENT_RULES = [
        { child: /^\/catalogue\/:/, parents: ['/category/:ids/*', '/category', '/shop'] },
        { child: /^\/shop\/checkout(\/|$)/, parents: ['/shop/checkout', '/shop/basket', '/cart'] },
        { child: /^\/shop\/basket\/(success|failed)$/, parents: ['/shop/basket', '/shop/checkout'] },
        { child: /^\/shop\/quote$/, parents: ['/shop/basket', '/shop/checkout'] },
        { child: /^\/shop\/orders$/, parents: ['/account/profile', '/account'] },
        { child: /^\/shop\/order$/, parents: ['/shop/orders'] },
        { child: /^\/shop\/returns$/, parents: ['/account/profile', '/shop/orders'] },
        { child: /^\/account\/(valuecard|payment-methods|change-email|change-password)$/, parents: ['/account/profile', '/account'] },
        { child: /^\/change-email\/confirm\//, parents: ['/account/change-email'] },
    ];
    for (const n of nodes) {
        if (assignedParent.has(n.key) || n.route === '/') continue;
        const clean = String(n.route || '').replace(/\/+$/, '');
        let matched = false;
        for (const cand of routeParentCandidates(clean)) {
            const p = byNormRoute.get(cand);
            if (p && p.key !== n.key && assignParent(p.key, n.key, 'route-prefix')) {
                matched = true;
                break;
            }
        }
        if (matched) continue;
        for (const rule of JOURNEY_PARENT_RULES) {
            if (!rule.child.test(clean)) continue;
            for (const pRoute of rule.parents) {
                const p = byNormRoute.get(pRoute);
                if (p && p.key !== n.key && assignParent(p.key, n.key, 'journey-rule')) {
                    matched = true;
                    break;
                }
            }
            if (matched) break;
        }
    }
    // Observed non-chrome links within the same branch (e.g. Login -> Register / Forgot password)
    for (const e of edges) {
        if (e.chrome || !e.from || !e.to || assignedParent.has(e.to)) continue;
        const fromNode = byKey.get(e.from);
        const toNode = byKey.get(e.to);
        if (!fromNode || !toNode || fromNode.route === '/' || toNode.route === '/') continue;
        if (fromNode.branch && fromNode.branch === toNode.branch) {
            assignParent(e.from, e.to, 'branch-link');
        }
    }

    for (const n of nodes) {
        const competing = competingParents.get(n.key);
        if (competing?.length) n.competingParents = competing;
        else delete n.competingParents;
        if (!assignedParent.has(n.key) && n.route !== '/' && !isStaffNode(n)) {
            n.unresolvedParentReason = 'Top-level entry in section (no explicit parent menu or route prefix)';
        } else {
            delete n.unresolvedParentReason;
        }
    }

    const roots = nodes
        .filter(n => !assignedParent.has(n.key))
        .sort((a, b) => {
            const aHome = a.route === '/' ? 0 : 1;
            const bHome = b.route === '/' ? 0 : 1;
            if (aHome !== bHome) return aHome - bHome;
            const aStaff = isStaffNode(a) ? 1 : 0;
            const bStaff = isStaffNode(b) ? 1 : 0;
            if (aStaff !== bStaff) return aStaff - bStaff;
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
    return { forest, connected, detached, childrenMap, competingParents };
}

function countDescendants(tree) {
    let total = 0;
    for (const child of tree.children) {
        total += 1 + countDescendants(child);
    }
    return total;
}

function childColumnCount(count) {
    return count > 5 ? Math.min(8, Math.max(2, Math.ceil(Math.sqrt(count)))) : 1;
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
            childSizes.push(measureTree(child, collapsed, depth + 1));
        }
        const cols = childColumnCount(childSizes.length);
        for (let start = 0; start < childSizes.length; start += cols) {
            const row = childSizes.slice(start, start + cols);
            const rowW = row.reduce((acc, size, index) => acc + size.bound.w + (index > 0 ? TREE_HORIZONTAL_SPACING : 0), 0);
            const rowH = row.reduce((acc, size) => Math.max(acc, size.bound.h), 0);
            maxChildW = Math.max(maxChildW, rowW);
            totalChildH += (totalChildH > 0 ? TREE_VERTICAL_SPACING : 0) + rowH;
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
    measured.node.cardH = measured.h - nodeNoteHeight(measured.node);
    measured.node.noteH = nodeNoteHeight(measured.node);
    measured.node.h = measured.h;

    if (measured.collapsed || !measured.children.length) return;
    const hStep = depth === 0 ? firstGapX : gapX;
    const cols = childColumnCount(measured.children.length);
    const rowHeights = [];
    for (let start = 0; start < measured.children.length; start += cols) {
        rowHeights.push(measured.children.slice(start, start + cols).reduce((acc, child) => Math.max(acc, child.bound.h), 0));
    }
    const childrenHeight = rowHeights.reduce((acc, height, index) => acc + height + (index > 0 ? gapY : 0), 0);
    let rowY = y + (measured.h - childrenHeight) / 2;

    for (let start = 0; start < measured.children.length; start += cols) {
        const row = measured.children.slice(start, start + cols);
        const rowH = rowHeights[Math.floor(start / cols)];
        let offset = 0;
        for (const child of row) {
            const childX = direction === 'left'
                ? x - hStep - offset - child.bound.w
                : x + measured.w + hStep + offset;
            // Place the card at the centre of its allocated subtree, not at its top.
            // Otherwise grandchildren extend above the section and overlap neighbouring rows.
            const childY = rowY + (rowH - child.h) / 2;
            placeSubtree(child, direction, childX, childY, depth + 1, gapX, firstGapX, gapY);
            offset += child.bound.w + gapX;
        }
        rowY += rowH + gapY;
    }
}

function countVisibleNodes(tree, hiddenKeys) {
    if (!tree || hiddenKeys.has(tree.node.key)) return 0;
    return 1 + (tree.children || []).reduce((acc, child) => acc + countVisibleNodes(child, hiddenKeys), 0);
}

const SECTION_ORDER = [
    'Catalogue',
    'Shopping',
    'Customer account',
    'Public website',
    'Support',
    'Authentication',
    'Administration',
    'Other pages',
];

function sectionPriority(tree) {
    const route = String(tree?.node?.route || '').replace(/\/+$/, '');
    const keyRoutes = ['/category/:ids/*', '/shop/basket', '/shop/checkout', '/account/profile', '/shop/orders', '/login', '/contact', '/blog', '/admin'];
    const idx = keyRoutes.indexOf(route);
    return idx >= 0 ? idx : 100 + route.split('/').length;
}

function buildSections(forest) {
    const homeTree = forest.find(tree => tree.node.route === '/') || null;
    const sections = [];
    const bySection = new Map();
    const pushToSection = (label, tree) => {
        const name = label || 'Other pages';
        if (!bySection.has(name)) bySection.set(name, []);
        bySection.get(name).push(tree);
    };

    if (homeTree) {
        sections.push({ id: 'section-home', label: 'Home', trees: [{ node: homeTree.node, children: [] }] });
        for (const child of homeTree.children) {
            pushToSection(child.node.section || child.node.branch || child.node.label || 'Other pages', child);
        }
    }

    const remaining = forest.filter(tree => tree !== homeTree);
    for (const tree of remaining) {
        const label = tree.node.section || tree.node.branch || 'Other pages';
        pushToSection(label, tree);
    }

    const orderedLabels = [
        ...SECTION_ORDER.filter(name => bySection.has(name)),
        ...[...bySection.keys()].filter(name => !SECTION_ORDER.includes(name)).sort((a, b) => a.localeCompare(b)),
    ];

    let sectionIndex = 0;
    for (const label of orderedLabels) {
        const trees = bySection.get(label) || [];
        if (!trees.length) continue;
        trees.sort((a, b) => sectionPriority(a) - sectionPriority(b) || (a.node.label || '').localeCompare(b.node.label || ''));
        sectionIndex += 1;
        const slug = String(label).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'section';
        sections.push({ id: `section-${sectionIndex}-${slug}`, label, trees });
    }
    return sections;
}

function layoutSectionedTree(forest, collapsed, hiddenKeys, gapX, gapY) {
    const sections = buildSections(forest);
    const measuredSections = sections.map(section => {
        const trees = section.trees.map(tree => measureTree(tree, collapsed, 0));
        const treeCols = childColumnCount(trees.length);
        const colWidths = [];
        const rowHeights = [];
        trees.forEach((tree, index) => {
            const col = index % treeCols;
            const row = Math.floor(index / treeCols);
            colWidths[col] = Math.max(colWidths[col] || 0, tree.bound.w);
            rowHeights[row] = Math.max(rowHeights[row] || 0, tree.bound.h);
        });
        const contentW = colWidths.reduce((acc, width, index) => acc + (width || 0) + (index > 0 ? gapX : 0), 0);
        const contentH = rowHeights.reduce((acc, height, index) => acc + (height || 0) + (index > 0 ? gapY : 0), 0);
        const width = Math.max(nodeWidth(section.trees[0]?.node || {}), contentW) + SECTION_PAD * 2;
        const height = SECTION_HEADER + SECTION_PAD * 2 + contentH;
        return { section, trees, cols: treeCols, colWidths, rowHeights, w: width, h: height };
    });
    const lanes = [];
    const placeSection = (entry, x, y) => {
        entry.lane = {
            id: entry.section.id,
            label: entry.section.label,
            count: entry.trees.reduce((acc, tree) => acc + countVisibleNodes(tree.tree, hiddenKeys), 0),
            x: Math.round(x),
            y: Math.round(y),
            w: Math.round(entry.w),
            h: Math.round(entry.h),
        };
        lanes.push(entry.lane);
        entry.trees.forEach((tree, index) => {
            const col = index % entry.cols;
            const row = Math.floor(index / entry.cols);
            let treeX = x + SECTION_PAD;
            for (let c = 0; c < col; c += 1) treeX += (entry.colWidths[c] || 0) + gapX;
            let treeY = y + SECTION_HEADER + SECTION_PAD;
            for (let r = 0; r < row; r += 1) treeY += (entry.rowHeights[r] || 0) + gapY;
            placeSubtree(tree, 'right', treeX, treeY + (tree.bound.h - tree.h) / 2, 0, gapX, TREE_FIRST_LEVEL_SPACING, gapY);
        });
    };

    const homeEntry = measuredSections.find(entry => entry.section.id === 'section-home');
    const rest = measuredSections.filter(entry => entry !== homeEntry);
    let curX = 0;
    let maxHeight = 0;
    if (homeEntry) {
        placeSection(homeEntry, 0, 0);
        maxHeight = Math.max(maxHeight, homeEntry.h);
        curX = homeEntry.w + SECTION_GAP;
    }
    if (rest.length) {
        const columns = rest.length > 8 ? Math.max(4, Math.ceil(Math.sqrt(rest.length))) : rest.length;
        const columnWidths = [];
        for (let i = 0; i < rest.length; i += 1) {
            const col = i % columns;
            columnWidths[col] = Math.max(columnWidths[col] || 0, rest[i].w);
        }
        let rowY = 0;
        for (let start = 0; start < rest.length; start += columns) {
            const row = rest.slice(start, start + columns);
            const rowHeight = row.reduce((acc, entry) => Math.max(acc, entry.h), 0);
            let x = curX;
            row.forEach((entry, index) => {
                placeSection(entry, x, rowY);
                x += columnWidths[index] + SECTION_GAP;
            });
            rowY += rowHeight + SECTION_GAP;
            maxHeight = Math.max(maxHeight, rowY - SECTION_GAP);
        }
    }
    return { lanes, maxHeight };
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

    let layoutLanes = [];
    if (direction === 'right' || direction === 'auto') {
        layoutLanes = layoutSectionedTree(forest, collapsed, hiddenKeys, gapX, gapY).lanes;
    } else {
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
                    n.cardH = nodeBaseHeight(n);
                    n.noteH = nodeNoteHeight(n);
                    n.h = nodeHeight(n);
                    rowH = Math.max(rowH, n.h);
                });
                rowY += rowH + gapY;
            }
        }
    }

    // Normalize coordinates so minX >= 0, minY >= 0
    const visibleNodes = (model?.nodes || []).filter(n => !hiddenKeys.has(n.key));
    let minX = Infinity, minY = Infinity, maxX = 200, maxY = 168;
    for (const n of visibleNodes) {
        minX = Math.min(minX, n.x);
        minY = Math.min(minY, n.y);
    }
    for (const lane of layoutLanes) {
        minX = Math.min(minX, lane.x);
        minY = Math.min(minY, lane.y);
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
        for (const lane of layoutLanes) {
            lane.x += shiftX;
            lane.y += shiftY;
            maxX = Math.max(maxX, lane.x + lane.w);
            maxY = Math.max(maxY, lane.y + lane.h);
        }
    }

    return {
        lanes: layoutLanes,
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

// The overview groups templates, never concrete product or record URLs.
export function sitemapBranch({route, access}) {
    const path = route.replace(/^\//, '');
    if (/^(admin|staff|management)(\/|$)/.test(path) || ['staff','admin'].includes(access)) return 'Administration';
    if (/^(login|logout|auth|activate|activate-account|register|sign-in|sign-up|change-email|forgot-password|reset-password)(\/|$)/.test(path)) return 'Authentication';
    if (/^(account|profile|dashboard|orders?|shop\/(orders?|returns?))(\/|$)/.test(path)) return 'Customer account';
    if (/^(category|catalogue|categories|products?|box-finder|search|packaging-for|collections)(\/|$)/.test(path)) return 'Catalogue';
    if (/^(basket|cart|checkout|shop|gift-vouchers)(\/|$)/.test(path)) return 'Shopping';
    if (/^(support|faq|help|privacy-request|contact)(\/|$)/.test(path)) return 'Support';
    if (access === 'customer') return 'Customer account';
    if (/^(?:$|:slug$|about(?:-|\/|$)|terms(?:-|\/|$)|privacy$|blog(?:\/|$))/.test(path)) return 'Public website';
    return access === 'unknown' ? 'Other pages' : 'Public website';
}

export function pageTitle(route) {
    if (route === '/') return 'Home';
    if (route === '/:slug') return 'Content page';
    if (route === '/catalogue/:sku') return 'Product detail';
    if (route === '/category/:ids/*') return 'Category';
    const parts = route.split('/').filter(Boolean);
    const words = parts.filter(s => !/^[:<*{]/.test(s));
    const label = words.at(-1) || 'Page';
    const title = ['success','failed','confirm'].includes(label) ? words.slice(-2).join(' ') : label;
    return title.replace(/[-_]/g, ' ').replace(/\b\w/g, c => c.toUpperCase()).replace(/^Faq$/, 'FAQ')
        + (parts.at(-1) !== label ? ' detail' : '');
}

export function sitemapIndex(data) {
    const branches = ['Public website','Catalogue','Shopping','Customer account','Authentication','Support','Administration','Other pages'];
    const pages = data.pages.map(p => {
        const label = p.label || pageTitle(p.route);
        const branch = sitemapBranch(p);
        const terms = [label, p.route, p.owner, ...p.aliases].join(' ').toLowerCase();
        return {...p, label, branch, terms};
    });
    const priority = p => ['/shop/orders','/shop/checkout','/','/category/:ids/*','/catalogue/:sku','/login','/admin'].includes(p.route) ? 0 : p.route.split('/').length;
    const groups = branches.map(name => ({name, pages:pages.filter(p=>p.branch===name)
        .sort((a,b)=>priority(a)-priority(b) || a.route.localeCompare(b.route))}))
        .filter(g=>g.pages.length);
    return {pages, groups, byId:new Map(pages.map(p=>[p.id,p]))};
}
