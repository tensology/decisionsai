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
