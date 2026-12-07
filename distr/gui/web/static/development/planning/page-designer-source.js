import { parseWireframe } from './wireframe.js?v=20261207-stencil-v3';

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

export function lintStencilPage(model, fracText = '') {
    if (!model?.layers?.size) return [];
    const findings = [];
    const fracLower = String(fracText || '').toLowerCase();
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
    return findings;
}
