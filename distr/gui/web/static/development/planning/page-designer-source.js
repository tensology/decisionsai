import { parseWireframe } from './wireframe.js?v=20270114-deterministic1';

export const WIDGETS = {
    row: 'row flow=row gap=12 w=fill change=add',
    stack: 'stack flow=col gap=12 w=fill change=add',
    card: 'card w=fill minh=120 pad="16" radius=8 line=trbl fill=white change=add',
    header: 'header "Header" w=fill flow=row justify=between align=center pad="12 20" pos=sticky top=0 fill=white line=b change=add',
    footer: 'footer "Footer" w=fill flow=row justify=between align=center pad="16 20" mar="auto 0 0 0" fill=light line=t change=add',
    heading: 'heading "Heading" fs=20 fw=600 change=add',
    text: 'text "Text" fs=14 change=add',
    button: 'button "Button" w=160 h=36 pad="8 16" variant=primary change=add',
    input: 'input "Text field" w=260 h=38 change=add',
    link: 'link "Link" route=/ change=add',
    image: 'image "Image" w=240 h=160 ratio=1.5 change=add',
    note: 'box "Agent instruction" w=fill pad="12" radius=6 change=add spec="Describe what to build here"',
};
const layouts = new Set(['screen', 'content', 'main', 'section', 'row', 'stack', 'card', 'form', 'grid', 'header', 'footer', 'nav', 'sidebar', 'hero']);

export function designPage(source, pageIndex) {
    const parsed = parseWireframe(source);
    const screen = parsed.sourceScreens[pageIndex];
    const layers = new Map();
    function visit(node, parent = null, depth = 0) {
        layers.set(node.line, { node, parent, depth });
        node.children.forEach(child => visit(child, node, depth + 1));
    }
    if (screen) visit(screen);
    const root = screen?.children.find(child => child.type === 'content') || screen;
    const template = parsed.templates.find(entry => entry.label === screen?.attrs.uses);
    return { id: screen?.id, root, layers, template, valid: Boolean(screen?.line) && !parsed.diagnostics.some(entry => entry.severity === 'error') };
}

export function insertionLayout(page, line) {
    let entry = page.layers.get(line);
    while (entry && entry.node.type !== 'screen') {
        if (layouts.has(entry.node.type)) return entry.node;
        entry = page.layers.get(entry.parent?.line);
    }
    return page.root;
}

function endOf(node) {
    const last = node.children.at(-1);
    return last ? endOf(last) : node.line;
}

// Last source line (1-based) owned by a node: its subtree plus any comment or
// "#|" annotation lines indented under it, so notes travel with their widget.
function blockEnd(lines, node) {
    let end = endOf(node);
    while (end < lines.length) {
        const next = lines[end];
        const indent = next.match(/^ */)[0].length;
        if (!next.trimStart().startsWith('#') || indent < node.column) break;
        end++;
    }
    return end;
}

// index (optional): insert before layout.children[index]; past the end (or omitted) appends.
export function addWidget(source, layout, widget, index) {
    if (!layout || !Object.hasOwn(WIDGETS, widget)) return null;
    const newline = source.includes('\r\n') ? '\r\n' : '\n';
    const lines = source.split(newline);
    const before = Number.isInteger(index) ? layout.children[index] : null;
    let end = before ? before.line - 1 : endOf(layout);
    if (!before) while (/^\s*#\|/.test(lines[end] || '')) end++;
    lines.splice(end, 0, ' '.repeat(layout.column + 1) + WIDGETS[widget]);
    return { source: lines.join(newline), line: end + 1 };
}

export function editWidgetLabel(source, node, label) {
    const newline = source.includes('\r\n') ? '\r\n' : '\n';
    const lines = source.split(newline);
    const attrs = Object.entries(node.attrs).filter(([key]) => key !== 'label');
    const tokens = [node.type, JSON.stringify(label.trim()), ...attrs.map(([key, value]) => `${key}=${JSON.stringify(value)}`)];
    lines[node.line - 1] = ' '.repeat(node.column - 1) + tokens.join(' ');
    return { source: lines.join(newline), line: node.line };
}

export function editWidgetLayout(source, node, values) {
    const newline = source.includes('\r\n') ? '\r\n' : '\n';
    const lines = source.split(newline);
    const attrs = { ...node.attrs };
    for (const [key, value] of Object.entries(values)) {
        if (value === '') delete attrs[key];
        else attrs[key] = value;
    }
    const quote = value => '"' + value.replaceAll('\\', '\\\\').replaceAll('"', '\\"') + '"';
    const tokens = [node.type, ...(node.label ? [quote(node.label)] : []),
        ...Object.entries(attrs).map(([key, value]) => `${key}=${quote(value)}`)];
    lines[node.line - 1] = ' '.repeat(node.column - 1) + tokens.join(' ');
    return { source: lines.join(newline), line: node.line };
}

export function moveWidget(source, node, layout, index) {
    const newline = source.includes('\r\n') ? '\r\n' : '\n';
    const lines = source.split(newline);
    const first = node.line - 1;
    const end = blockEnd(lines, node);
    const before = layout.children[index];
    const destination = before ? before.line - 1 : blockEnd(lines, layout);
    if (destination >= first && destination <= end) return null;
    const offset = layout.column + 2 - node.column;
    const block = lines.splice(first, end - first).map(line => {
        if (!line.trim()) return line;
        return offset >= 0 ? ' '.repeat(offset) + line : line.slice(Math.min(-offset, line.match(/^ */)[0].length));
    });
    const insert = destination > end ? destination - block.length : destination;
    lines.splice(insert, 0, ...block);
    return { source: lines.join(newline), line: insert + 1 };
}

export function removeWidget(source, node, parent) {
    if (!node || !parent || node.type === 'screen' || node.type === 'content') return null;
    const newline = source.includes('\r\n') ? '\r\n' : '\n';
    const lines = source.split(newline);
    lines.splice(node.line - 1, blockEnd(lines, node) - node.line + 1);
    const siblings = parent.children;
    const index = siblings.indexOf(node);
    const neighbour = siblings[index - 1] || null;
    return { source: lines.join(newline), line: neighbour ? neighbour.line : parent.line };
}

export function duplicateWidget(source, node, parent) {
    if (!node || !parent || node.type === 'screen' || node.type === 'content') return null;
    const newline = source.includes('\r\n') ? '\r\n' : '\n';
    const lines = source.split(newline);
    const first = node.line - 1;
    const end = blockEnd(lines, node);
    const clone = lines.slice(first, end);
    lines.splice(end, 0, ...clone);
    return { source: lines.join(newline), line: end + 1 };
}

export function wrapWidget(source, node, parent, wrapper = 'card') {
    if (!node || !parent || node.type === 'screen' || node.type === 'content') return null;
    const template = WIDGETS[wrapper] || WIDGETS.card;
    const newline = source.includes('\r\n') ? '\r\n' : '\n';
    const lines = source.split(newline);
    const first = node.line - 1;
    const end = blockEnd(lines, node);
    const indent = ' '.repeat(Math.max(0, node.column - 1));
    const inner = lines.slice(first, end).map(line => (line.trim() ? '  ' + line : line));
    lines.splice(first, end - first, indent + template, ...inner);
    return { source: lines.join(newline), line: node.line };
}

export const SECTION_PRESETS = {
    navbar: {
        label: 'Navbar',
        desc: 'Sticky top bar with brand, links & CTA',
        lines: [
            'header w=fill flow=row justify=between align=center pad="12 24" pos=sticky top=0 fill=white line=b change=add',
            '  heading "Brand" fs=18 fw=700',
            '  row flow=row gap=16 align=center',
            '    link "Features" route=/features',
            '    link "Pricing" route=/pricing',
            '    link "Docs" route=/docs',
            '    button "Get started" w=130 h=34 variant=primary',
        ],
    },
    hero: {
        label: 'Hero',
        desc: 'Centered headline, copy & dual CTAs',
        lines: [
            'section w=fill flow=col align=center gap=16 pad="48 24" fill=light radius=12 change=add',
            '  heading "Build faster with live stencils" fs=32 fw=700 ta=center',
            '  text "Design real layouts, link flows, and hand crisp specs straight to your coding agent." fs=16 ta=center maxw=640',
            '  row flow=row gap=12 justify=center',
            '    button "Start free" w=150 h=40 variant=primary',
            '    button "View demo" w=140 h=40',
        ],
    },
    auth: {
        label: 'Auth card',
        desc: 'Centered sign-in form with fields & submit',
        lines: [
            'card w=fill maxw=420 mar="32 auto" pad="24" gap=14 flow=col fill=white radius=12 line=trbl shadow=true change=add',
            '  heading "Sign in" fs=22 fw=700',
            '  input "Email address" type=email w=fill h=38',
            '  input "Password" type=password w=fill h=38',
            '  button "Sign in" w=fill h=40 variant=primary',
            '  link "Forgot password?" route=/forgot-password',
        ],
    },
    cardGrid: {
        label: '4-Col Grid',
        desc: 'Responsive 4-column card grid (1-col on phone)',
        lines: [
            'grid w=fill columns=4 gap=16 at768="columns:1" change=add',
            '  card fill=white radius=8 line=trbl rep=4 items="Category 1|Category 2|Category 3|Category 4"',
            '    image "Category 1" ratio=1',
            '    box pos=abs bottom=0 left=0 right=0 fill=light pad="8"',
            '      text "Category 1" fs=14 bold=true ta=center',
        ],
    },
    table: {
        label: 'Data table',
        desc: 'Search toolbar + structured rows card',
        lines: [
            'section w=fill flow=col gap=12 change=add',
            '  row w=fill flow=row justify=between align=center gap=12',
            '    input "Search records..." type=search w=260 h=36',
            '    button "+ New item" w=130 h=36 variant=primary',
            '  card w=fill flow=col fill=white radius=8 line=trbl',
            '    row w=fill flow=row justify=between pad="10 16" fill=light line=b',
            '      text "Name" fw=700 fs=12',
            '      text "Status" fw=700 fs=12',
            '      text "Updated" fw=700 fs=12',
            '    row w=fill flow=row justify=between pad="12 16" line=b rep=4 items="Order #1042|Order #1043|Order #1044|Order #1045"',
            '      text "Order #1042" fs=13',
            '      text "Active" fs=12 tone=muted',
            '      text "Today" fs=12 tone=muted',
        ],
    },
    sidebarShell: {
        label: 'Sidebar shell',
        desc: '2-column sidebar + main workspace (stacks on phone)',
        lines: [
            'row w=fill flow=row gap=20 at768="flow:col" change=add',
            '  sidebar w=240 pad="16" gap=8 flow=col fill=white radius=8 line=trbl',
            '    heading "Filters" fs=15 fw=700',
            '    link "All items" route=/ rep=5 items="All items|Active|Pending|Archived|Drafts"',
            '  main grow=1 flow=col gap=16',
            '    heading "Workspace" fs=22 fw=700',
            '    card w=fill minh=220 pad="20" fill=white radius=8 line=trbl',
            '      text "Main content area" fs=14 tone=muted',
        ],
    },
    modal: {
        label: 'Modal',
        desc: 'Dialog card with title, body & action footer',
        lines: [
            'card w=fill maxw=480 mar="24 auto" pad="20" gap=14 flow=col fill=white radius=12 line=trbl shadow=true change=add',
            '  heading "Confirm action" fs=18 fw=700',
            '  text "Review the details below before applying this change." fs=14 tone=muted',
            '  row w=fill flow=row justify=end gap=10',
            '    button "Cancel" w=100 h=36',
            '    button "Confirm" w=120 h=36 variant=primary',
        ],
    },
};

export function addSectionPreset(source, layout, presetKey, index) {
    const preset = SECTION_PRESETS[presetKey];
    if (!layout || !preset) return null;
    const newline = source.includes('\r\n') ? '\r\n' : '\n';
    const lines = source.split(newline);
    const before = Number.isInteger(index) ? layout.children[index] : null;
    let end = before ? before.line - 1 : endOf(layout);
    if (!before) while (/^\s*#\|/.test(lines[end] || '')) end++;
    const pad = ' '.repeat(layout.column + 1);
    const block = preset.lines.map(line => pad + line);
    lines.splice(end, 0, ...block);
    return { source: lines.join(newline), line: end + 1 };
}

export function extractNodeSubtree(source, node) {
    if (!node) return '';
    const newline = source.includes('\r\n') ? '\r\n' : '\n';
    const lines = source.split(newline);
    const first = Math.max(0, node.line - 1);
    const end = blockEnd(lines, node);
    return lines.slice(first, end).join('\n');
}

const LINT_CONTROLS = new Set(['button', 'link', 'input', 'select', 'textarea', 'checkbox', 'radio']);

export function validateMentions(specText = '', { layers = new Set(), pages = new Set(), erdTables = new Set() } = {}) {
    const broken = [];
    const text = String(specText || '');
    const re = /@(layer|page|table):([A-Za-z0-9_.-]+)/g;
    let m;
    while ((m = re.exec(text)) !== null) {
        const [, kind, target] = m;
        if (kind === 'layer' && layers.size && !layers.has(target.toLowerCase())) {
            broken.push({ token: m[0], kind, target });
        } else if (kind === 'page' && pages.size && !pages.has(target.toLowerCase())) {
            broken.push({ token: m[0], kind, target });
        } else if (kind === 'table' && erdTables.size) {
            const tableName = target.split('.')[0].toLowerCase();
            if (!erdTables.has(tableName)) broken.push({ token: m[0], kind, target });
        }
    }
    return broken;
}

export function lintStencilPage(model, fracText = '', { pages = [], erdTables = [] } = {}) {
    if (!model?.layers?.size) return [];
    const findings = [];
    const fracLower = String(fracText || '').toLowerCase();
    const layerNames = new Set();
    const pageSet = new Set((pages || []).map(p => String(p || '').toLowerCase()));
    const erdSet = new Set((erdTables || []).map(t => String(t || '').toLowerCase()));
    let screenTitle = '';
    let hasDataView = false;
    let hasEmptyState = false;

    for (const [, { node }] of model.layers) {
        const lbl = (node.label || node.attrs?.label || '').trim();
        if (lbl) layerNames.add(lbl.toLowerCase());
        if (node.attrs?.id) layerNames.add(String(node.attrs.id).toLowerCase());
        if (node.type === 'screen') screenTitle = lbl.toLowerCase();
        if (node.type === 'table' || node.type === 'list') hasDataView = true;
        if (node.attrs?.state === 'empty') hasEmptyState = true;
    }

    for (const [line, { node }] of model.layers) {
        const type = node.type;
        const attrs = node.attrs || {};
        const label = (node.label || attrs.label || '').trim();
        if (type === 'screen') {
            const route = (attrs.route || '').trim();
            const layer = attrs.layer || '';
            if (!route && layer !== 'guidance') {
                findings.push({ severity: 'warning', code: 'MISSING_ROUTE', line, message: 'Page has no route= attribute.' });
            } else if (route && fracLower && !['ajax', 'guidance'].includes(layer)) {
                const matched = route === '/' ? /(?:^|[\s(`"'])\/(?:$|[\s)`"',.:;])/.test(fracLower) : fracLower.includes(route.toLowerCase());
                if (!matched) findings.push({ severity: 'info', code: 'NO_FRAC_LINK', line, message: `Route "${route}" is not referenced in FRAC yet.` });
            }
            continue;
        }
        if (LINT_CONTROLS.has(type) && !label) {
            findings.push({ severity: 'warning', code: 'UNLABELED_CONTROL', line, message: `${type[0].toUpperCase() + type.slice(1)} at line ${line} has no visible label.` });
        }
        if (type === 'heading' && screenTitle && label.toLowerCase() === screenTitle && !attrs.change) {
            findings.push({ severity: 'info', code: 'DUPLICATE_TITLE', line, message: `Heading "${label}" repeats the page title.` });
        }
        if (attrs.spec) {
            const broken = validateMentions(attrs.spec, { layers: layerNames, pages: pageSet, erdTables: erdSet });
            for (const b of broken) {
                findings.push({ severity: 'warning', code: 'BROKEN_MENTION', line, message: `Unresolved reference ${b.token} in agent note.` });
            }
        }
        if (type === 'grid') {
            const cols = Number(attrs.columns || 0);
            if (cols >= 3 && !attrs.at768) {
                findings.push({ severity: 'warning', code: 'GRID_NO_MOBILE', line, message: `${cols}-column grid has no at768 mobile breakpoint.` });
            }
        }
        if (['abs', 'fixed', 'sticky'].includes(attrs.pos)) {
            if (!['top', 'bottom', 'left', 'right'].some(k => attrs[k] !== undefined && attrs[k] !== '')) {
                findings.push({ severity: 'warning', code: 'POS_NO_ANCHOR', line, message: `Positioned ${type} (pos=${attrs.pos}) has no top/bottom/left/right anchor.` });
            }
        }
    }
    if (hasDataView && !hasEmptyState) {
        findings.push({ severity: 'info', code: 'MISSING_EMPTY_STATE', line: 1, message: 'Data table/list has no state="empty" companion layer.' });
    }
    return findings;
}

// Ported from AFFiNE BlockSuite (MIT License): affine/gfx/template/src/toolbar/builtin-templates.ts
export function lcsScore(a, b) {
    const text1 = String(a || '').toLowerCase();
    const text2 = String(b || '').toLowerCase();
    if (!text1 || !text2) return 0;
    const m = text1.length, n = text2.length;
    const prev = new Array(n + 1).fill(0);
    const curr = new Array(n + 1).fill(0);
    for (let i = 1; i <= m; i++) {
        for (let j = 1; j <= n; j++) {
            curr[j] = text1[i - 1] === text2[j - 1] ? prev[j - 1] + 1 : Math.max(prev[j], curr[j - 1]);
        }
        for (let j = 0; j <= n; j++) prev[j] = curr[j];
    }
    return prev[n];
}

export function rankInsertEntries(query, entries = []) {
    const q = String(query || '').trim().toLowerCase();
    const list = Array.isArray(entries) ? entries : [];
    if (!q) return list.slice();
    const scored = [];
    for (const entry of list) {
        const label = String(entry.label || entry.title || entry.name || '').toLowerCase();
        const hay = `${label} ${String(entry.desc || entry.description || '')} ${(entry.tags || []).join(' ')}`.toLowerCase();
        let rank = 0;
        if (label === q) rank = 1000;
        else if (label.startsWith(q)) rank = 800;
        else if (label.includes(q)) rank = 600;
        else if (hay.includes(q)) rank = 400;
        else {
            const lcs = lcsScore(q, label || hay);
            const ratio = lcs / Math.max(1, q.length);
            if (lcs >= Math.min(q.length, 2) && ratio >= 0.7) rank = Math.round(ratio * 200);
        }
        if (rank > 0) scored.push({ entry, rank, label });
    }
    scored.sort((a, b) => b.rank - a.rank || a.label.localeCompare(b.label));
    return scored.map(item => item.entry);
}

export function insertLibraryWire(source, layout, wireBody, index) {
    if (!layout || typeof wireBody !== 'string') return null;
    const rawLines = wireBody.replace(/\r\n/g, '\n').split('\n').filter(ln => ln.trim());
    if (!rawLines.length) return null;
    // Strip an outer `screen` header if a page-template was inserted inside a page.
    let bodyLines = rawLines;
    if (/^\s*screen\b/.test(bodyLines[0])) {
        bodyLines = bodyLines.slice(1);
        if (!bodyLines.length) return null;
    }
    const minIndent = Math.min(...bodyLines.map(ln => ln.match(/^ */)[0].length));
    const normalized = bodyLines.map(ln => ln.slice(minIndent));
    const newline = source.includes('\r\n') ? '\r\n' : '\n';
    const lines = source.split(newline);
    const before = Number.isInteger(index) ? layout.children[index] : null;
    let end = before ? before.line - 1 : endOf(layout);
    if (!before) while (/^\s*#\|/.test(lines[end] || '')) end++;
    const pad = ' '.repeat(layout.column + 1);
    const block = normalized.map(ln => (ln.trim() ? pad + ln : ln));
    lines.splice(end, 0, ...block);
    return { source: lines.join(newline), line: end + 1 };
}

export function removeWidgets(source, nodes, parent) {
    if (!parent || !Array.isArray(nodes) || !nodes.length) return null;
    const valid = nodes
        .filter(n => n && n.type !== 'screen' && n.type !== 'content')
        .sort((a, b) => a.line - b.line);
    if (!valid.length) return null;
    const newline = source.includes('\r\n') ? '\r\n' : '\n';
    const lines = source.split(newline);
    const ranges = valid.map(n => ({ first: n.line - 1, end: blockEnd(lines, n) }));
    for (let i = ranges.length - 1; i >= 0; i--) {
        const { first, end } = ranges[i];
        lines.splice(first, end - first);
    }
    const firstIdx = parent.children.indexOf(valid[0]);
    const remaining = parent.children.filter(c => !valid.includes(c));
    const nextNode = remaining[Math.max(0, firstIdx - 1)] || remaining[0] || parent;
    return { source: lines.join(newline), line: Math.min(nextNode.line, lines.length) };
}

export function wrapWidgets(source, nodes, parent, wrapper = 'card') {
    if (!parent || !Array.isArray(nodes) || !nodes.length) return null;
    const valid = nodes
        .filter(n => n && n.type !== 'screen' && n.type !== 'content')
        .sort((a, b) => a.line - b.line);
    if (!valid.length) return null;
    if (valid.length === 1) return wrapWidget(source, valid[0], parent, wrapper);
    const template = WIDGETS[wrapper] || WIDGETS.card;
    const newline = source.includes('\r\n') ? '\r\n' : '\n';
    const lines = source.split(newline);
    const ranges = valid.map(n => ({ first: n.line - 1, end: blockEnd(lines, n), indent: n.column - 1 }));
    const targetIndent = ' '.repeat(Math.max(0, ranges[0].indent));
    const collected = [];
    for (const r of ranges) {
        const slice = lines.slice(r.first, r.end).map(ln => {
            if (!ln.trim()) return ln;
            const delta = ranges[0].indent - r.indent;
            const adjusted = delta >= 0 ? ' '.repeat(delta) + ln : ln.slice(Math.min(-delta, ln.match(/^ */)[0].length));
            return '  ' + adjusted;
        });
        collected.push(...slice);
    }
    const insertLine = ranges[0].first;
    for (let i = ranges.length - 1; i >= 0; i--) {
        lines.splice(ranges[i].first, ranges[i].end - ranges[i].first);
    }
    lines.splice(insertLine, 0, targetIndent + template, ...collected);
    return { source: lines.join(newline), line: insertLine + 1 };
}

/**
 * Compact 64x40 schematic SVG thumbnail for entries in the Page Designer / quick-insert menu.
 */
export function renderMiniBlockThumb(entry) {
    const kind = entry?.kind || 'widget';
    const key = entry?.widgetKey || entry?.presetKey || '';
    const wireText = kind === 'preset' && SECTION_PRESETS[key]
        ? SECTION_PRESETS[key].lines.join('\n')
        : String(entry?.wire || '');
    const wrap = (body) => `<svg viewBox="0 0 64 40" width="52" height="34" aria-hidden="true" focusable="false">${body}</svg>`;

    if (kind === 'widget') {
        const shapes = {
            row: '<rect x="6" y="10" width="15" height="20" rx="2" fill="#cbd5e1"/><rect x="24" y="10" width="16" height="20" rx="2" fill="#cbd5e1"/><rect x="43" y="10" width="15" height="20" rx="2" fill="#cbd5e1"/>',
            stack: '<rect x="10" y="6" width="44" height="7" rx="2" fill="#cbd5e1"/><rect x="10" y="16" width="44" height="7" rx="2" fill="#cbd5e1"/><rect x="10" y="26" width="44" height="7" rx="2" fill="#cbd5e1"/>',
            card: '<rect x="8" y="6" width="48" height="28" rx="4" fill="#ffffff" stroke="#94a3b8" stroke-width="1.5"/><rect x="14" y="12" width="24" height="4" rx="1.5" fill="#1e293b"/><rect x="14" y="20" width="36" height="3" rx="1" fill="#94a3b8"/>',
            header: '<rect x="4" y="8" width="56" height="11" rx="2" fill="#1e293b"/><rect x="9" y="12" width="14" height="3" rx="1" fill="#f8fafc"/><rect x="43" y="11" width="12" height="5" rx="1.5" fill="#f97316"/>',
            footer: '<rect x="4" y="21" width="56" height="11" rx="2" fill="#e2e8f0"/><rect x="9" y="25" width="16" height="3" rx="1" fill="#64748b"/><rect x="41" y="25" width="14" height="3" rx="1" fill="#94a3b8"/>',
            heading: '<rect x="8" y="14" width="38" height="6" rx="2" fill="#0f172a"/><rect x="8" y="23" width="24" height="3" rx="1" fill="#94a3b8"/>',
            text: '<rect x="8" y="12" width="46" height="3" rx="1" fill="#64748b"/><rect x="8" y="18" width="42" height="3" rx="1" fill="#94a3b8"/><rect x="8" y="24" width="28" height="3" rx="1" fill="#94a3b8"/>',
            button: '<rect x="14" y="13" width="36" height="14" rx="4" fill="#f97316"/><rect x="22" y="18.5" width="20" height="3" rx="1" fill="#ffffff"/>',
            input: '<rect x="8" y="13" width="48" height="14" rx="3" fill="#ffffff" stroke="#64748b" stroke-width="1.5"/><rect x="13" y="18.5" width="18" height="3" rx="1" fill="#94a3b8"/>',
            link: '<rect x="16" y="17" width="32" height="3.5" rx="1.5" fill="#2563eb"/><line x1="16" y1="23" x2="48" y2="23" stroke="#2563eb" stroke-width="1.4"/>',
            image: '<rect x="10" y="6" width="44" height="28" rx="3" fill="#e2e8f0" stroke="#94a3b8" stroke-width="1.2"/><path d="M14 29l11-11 8 8 6-5 11 8z" fill="#64748b"/><circle cx="22" cy="14" r="3" fill="#f97316"/>',
            note: '<rect x="8" y="8" width="48" height="24" rx="3" fill="#fff7ed" stroke="#f97316" stroke-dasharray="3 2" stroke-width="1.4"/><rect x="13" y="14" width="26" height="3" rx="1" fill="#ea580c"/><rect x="13" y="20" width="34" height="2.5" rx="1" fill="#fb923c"/>',
        };
        return wrap(shapes[key] || shapes.card);
    }

    if (key === 'hero') {
        return wrap('<rect x="16" y="8" width="32" height="5" rx="1.5" fill="#0f172a"/><rect x="12" y="16" width="40" height="3" rx="1" fill="#94a3b8"/><rect x="16" y="24" width="15" height="7" rx="2.5" fill="#f97316"/><rect x="34" y="24" width="14" height="7" rx="2.5" fill="#cbd5e1"/>');
    }
    if (key === 'features') {
        return wrap('<rect x="6" y="7" width="15" height="26" rx="2.5" fill="#ffffff" stroke="#94a3b8"/><rect x="24.5" y="7" width="15" height="26" rx="2.5" fill="#ffffff" stroke="#94a3b8"/><rect x="43" y="7" width="15" height="26" rx="2.5" fill="#ffffff" stroke="#94a3b8"/>');
    }
    if (key === 'split') {
        return wrap('<rect x="6" y="10" width="24" height="4" rx="1" fill="#0f172a"/><rect x="6" y="17" width="22" height="3" rx="1" fill="#94a3b8"/><rect x="6" y="24" width="14" height="6" rx="2" fill="#f97316"/><rect x="35" y="8" width="23" height="24" rx="3" fill="#cbd5e1"/>');
    }
    if (key === 'form') {
        return wrap('<rect x="10" y="5" width="44" height="30" rx="3" fill="#ffffff" stroke="#94a3b8"/><rect x="15" y="10" width="20" height="3" rx="1" fill="#0f172a"/><rect x="15" y="16" width="34" height="5" rx="1.5" fill="#e2e8f0"/><rect x="15" y="25" width="18" height="6" rx="2" fill="#f97316"/>');
    }
    if (key === 'modal') {
        return wrap('<rect x="6" y="4" width="52" height="32" rx="3" fill="#e2e8f0"/><rect x="13" y="7" width="38" height="26" rx="3" fill="#ffffff" stroke="#475569"/><rect x="17" y="12" width="20" height="3.5" rx="1" fill="#0f172a"/><rect x="33" y="24" width="14" height="5" rx="1.5" fill="#f97316"/>');
    }

    const lower = wireText.toLowerCase();
    const parts = [];
    if (/\bheader\b/.test(lower)) parts.push('<rect x="6" y="5" width="52" height="6" rx="1.5" fill="#1e293b"/>');
    if (/\bgrid\b|\brow\b/.test(lower)) {
        parts.push('<rect x="6" y="14" width="24" height="18" rx="2" fill="#ffffff" stroke="#94a3b8"/><rect x="34" y="14" width="24" height="18" rx="2" fill="#ffffff" stroke="#94a3b8"/>');
    } else if (/\binput\b|\bfield\b|\bform\b/.test(lower)) {
        parts.push('<rect x="10" y="14" width="44" height="5" rx="1.5" fill="#e2e8f0" stroke="#94a3b8"/><rect x="10" y="22" width="44" height="5" rx="1.5" fill="#e2e8f0" stroke="#94a3b8"/><rect x="10" y="30" width="18" height="5" rx="1.5" fill="#f97316"/>');
    } else if (/\bbutton\b/.test(lower)) {
        parts.push('<rect x="10" y="14" width="38" height="4" rx="1" fill="#0f172a"/><rect x="10" y="21" width="44" height="3" rx="1" fill="#94a3b8"/><rect x="10" y="28" width="18" height="6" rx="2" fill="#f97316"/>');
    } else {
        parts.push('<rect x="8" y="13" width="48" height="20" rx="3" fill="#ffffff" stroke="#94a3b8"/><rect x="14" y="18" width="28" height="3.5" rx="1" fill="#1e293b"/><rect x="14" y="24" width="36" height="3" rx="1" fill="#94a3b8"/>');
    }
    return wrap(parts.join(''));
}
