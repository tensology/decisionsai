/* Wireframe DSL v1. Two spaces per level; labels and attribute values may be
 * quoted (backslash escapes the next character). No expressions are evaluated.
 * parseWireframe retains the first-screen shape for existing consumers and adds
 * screens/templates/diagnostics. renderWireframe(source, title, pageId?) renders
 * one page. bind/binding/requirement/route are annotations, not runtime code.
 * Diagnostics: {severity: 'error'|'warning', code, line, column, message, evidence}.
 * Errors are fail-closed at render time. Templates use named slot/content nodes;
 * overriding content replaces a slot's default children, including in inheritance.
 */
const LIMIT = { source: 200000, nodes: 5000, depth: 32, expanded: 10000, label: 2048, height: 200000 };
const containers = new Set('screen template slot content main nav sidebar header hero footer section stack row grid card form list item table menu tabs tab modal dialog alert toast draglist box'.split(' '));
const leaves = 'field input textarea select dropdown option checkbox radio toggle slider date calendar button link column badge avatar image divider spacer chart progress text heading'.split(' ');
const types = new Set([...containers, ...leaves]);
const common = 'id label width height gap padding bind binding erd state template_lock requirement disabled w h grow span maxw minh ratio mar pad flow columns tracks rgap cgap wrap justify align self pos top right bottom left z fill line radius shadow lines tw fs lh fw bold ta tone approx clip rep items show at768 change spec'.split(' ');
const attributes = {
    screen: 'device uses parent project_shell route layer method layout vw ph bg note breakpoint', template: 'uses', slot: 'name', content: 'name',
    grid: 'columns', row: '', sidebar: '', header: '', hero: '', footer: '', section: '', input: 'type name value placeholder required min max step',
    field: 'type name value placeholder required min max step', textarea: 'name value placeholder required rows',
    select: 'name value placeholder required options', dropdown: 'name value placeholder required options',
    option: 'value selected', checkbox: 'name checked value required', radio: 'name checked value required',
    toggle: 'name checked', slider: 'name value min max step', date: 'name value required min max',
    calendar: 'value', button: 'variant primary action href route', link: 'href route active',
    nav: 'active', tab: 'active', tabs: 'active', table: 'source', column: 'field',
    image: 'alt src asset', avatar: 'initials', progress: 'value max', chart: 'kind source',
    draglist: 'source', list: 'source', dialog: 'open', modal: 'open', alert: 'variant', toast: 'variant'
};
const booleanAttrs = new Set('disabled required checked selected primary active open wrap shadow bold approx clip'.split(' '));
const numberBounds = { width: [80, 1600], height: [0, 20000], gap: [0, 400], padding: [0, 80], columns: [1, 12], rows: [1, 40] };
const inputTypes = new Set('text email password number tel url search time datetime-local month week color'.split(' '));
const esc = value => String(value ?? '').replace(/[\u0000-\u0008\u000b-\u001f\u007f\ud800-\udfff\ufffe\uffff]/gu, '\ufffd').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const shown = node => node.label || node.attrs.label || '';
const numeric = (node, key, fallback) => node.attrs[key] === undefined ? fallback : Number(node.attrs[key]);
const enabled = (node, key) => node.attrs[key] === 'true';
const localURL = value => /^(?:#[^\s\\]*|\/(?!\/)[^\s\\]*)$/.test(value) && !/[\u0000-\u001f\u007f]/.test(value);

function diagnostic(list, node, code, message, severity = 'error') {
    list.push({ severity, code, line: node?.line || 0, column: node?.column || 1,
        message, evidence: String(node?.raw || '').slice(0, 240) });
}

function tokenize(value) {
    const tokens = [];
    let token = '', quote = '', started = false, quotedLabel = false, closed = false;
    for (let i = 0; i < value.length; i++) {
        const c = value[i];
        if (quote) {
            if (c === '\\') {
                if (++i === value.length) throw new Error('Trailing escape in quoted value.');
                token += value[i];
            } else if (c === quote) { quote = ''; closed = true; }
            else token += c;
        } else if (/\s/.test(c)) {
            if (started) tokens.push({ value: token, quotedLabel });
            token = ''; started = false; quotedLabel = false; closed = false;
        } else if (closed) throw new Error('Expected whitespace after a quoted value.');
        else if (c === '"' || c === "'") {
            if (started && !/^[A-Za-z][\w-]*=$/.test(token)) throw new Error('Quotes must enclose an entire label or attribute value.');
            quotedLabel = !started; quote = c; started = true;
        } else { token += c; started = true; }
    }
    if (quote) throw new Error('Unterminated quoted value.');
    if (started) tokens.push({ value: token, quotedLabel });
    return tokens;
}

function validate(node, diagnostics) {
    const allowed = new Set([...common, ...(attributes[node.type] || '').split(' ')]);
    for (const [key, value] of Object.entries(node.attrs)) {
        if (!allowed.has(key)) diagnostic(diagnostics, node, 'UNKNOWN_ATTRIBUTE', `Unsupported attribute "${key}" on ${node.type}.`);
        if (booleanAttrs.has(key) && !['true', 'false'].includes(value)) diagnostic(diagnostics, node, 'INVALID_BOOLEAN', `${key} must be true or false.`);
        if (Object.hasOwn(numberBounds, key)) {
            const [min, max] = numberBounds[key];
            if (!/^\d+(?:\.\d+)?$/.test(value) || !Number.isFinite(Number(value)) || Number(value) < min || Number(value) > max || (['columns', 'rows'].includes(key) && !Number.isInteger(Number(value)))) {
                diagnostic(diagnostics, node, 'INVALID_BOUND', `${key} must be finite and between ${min} and ${max}${['columns', 'rows'].includes(key) ? ' (integer)' : ''}.`);
            }
        }
    }
    if (node.attrs.id !== undefined && !/^[A-Za-z][\w-]{0,63}$/.test(node.attrs.id)) diagnostic(diagnostics, node, 'INVALID_ID', 'id must start with a letter and contain at most 64 letters, digits, underscores or hyphens.');
    if (node.attrs.type && !inputTypes.has(node.attrs.type)) diagnostic(diagnostics, node, 'INPUT_TYPE', `Unsupported input type "${node.attrs.type}"; use dedicated checkbox, radio or date components.`);
    if (node.attrs.device && !['desktop', 'tablet', 'mobile'].includes(node.attrs.device)) diagnostic(diagnostics, node, 'DEVICE', 'device must be desktop, tablet or mobile.');
    if (node.attrs.layer && !['frontend', 'backend', 'ajax', 'guidance'].includes(node.attrs.layer)) diagnostic(diagnostics, node, 'LAYER', 'layer must be frontend, backend, ajax or guidance.');
    if (node.attrs.method && !/^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)$/i.test(node.attrs.method)) diagnostic(diagnostics, node, 'METHOD', 'Unsupported HTTP method.');
    for (const key of ['href', 'route']) if (node.attrs[key] !== undefined && !localURL(node.attrs[key])) diagnostic(diagnostics, node, 'UNSAFE_URL', `${key} must be a local anchor or absolute local route.`);
    if (node.attrs.src !== undefined) diagnostic(diagnostics, node, 'UNSUPPORTED_SOURCE', 'Images are offline placeholders; src is not fetched.', 'warning');
    if (node.attrs.asset !== undefined && !/^[1-9]\d{0,15}$/.test(node.attrs.asset)) diagnostic(diagnostics, node, 'INVALID_ASSET', 'asset must be an uploaded project image ID.');
    if (node.attrs.source !== undefined) diagnostic(diagnostics, node, 'STATIC_SOURCE', 'source is metadata only; no data is fetched or generated.', 'warning');
    if (['calendar', 'tabs', 'tab', 'dialog', 'modal'].includes(node.type)) diagnostic(diagnostics, node, 'STATIC_INTERACTION', `${node.type} is shown inline; ${node.type === 'calendar' ? 'date selection uses the date control' : 'switching, opening and closing are not implemented'}.`, 'warning');
    if (node.attrs.variant !== undefined && node.type !== 'button') diagnostic(diagnostics, node, 'STATIC_STATE', 'variant is metadata only on this component.', 'warning');
    if (node.type === 'button' && node.attrs.variant && !['primary', 'secondary', 'default'].includes(node.attrs.variant)) diagnostic(diagnostics, node, 'UNSUPPORTED_VARIANT', 'Button variant supports primary, secondary or default.');
    if (node.attrs.disabled !== undefined && !['input', 'field', 'textarea', 'select', 'dropdown', 'checkbox', 'radio', 'toggle', 'slider', 'date', 'button', 'calendar', 'form'].includes(node.type)) diagnostic(diagnostics, node, 'UNSUPPORTED_DISABLED', 'disabled is supported only on form controls, forms and calendars.');
    if (['input', 'field'].includes(node.type) && node.attrs.type !== 'number' && ['min', 'max', 'step'].some(key => node.attrs[key] !== undefined)) diagnostic(diagnostics, node, 'UNSUPPORTED_BOUND', 'min/max/step on input/field require type=number; use date for ISO dates.');
    if (node.attrs.action !== undefined) diagnostic(diagnostics, node, 'STATIC_ACTION', 'action is metadata only; preview buttons do not execute actions or submit forms.', 'warning');
    if (node.type === 'draglist') diagnostic(diagnostics, node, 'STATIC_DRAGLIST', 'Drag handles are visual only; reordering is not implemented.', 'warning');
    if (node.type === 'chart') diagnostic(diagnostics, node, 'STATIC_CHART', 'Chart is an empty plotting frame; source and kind do not render data.', 'warning');
    if (['input', 'field', 'slider', 'progress'].includes(node.type) && (node.type === 'slider' || node.type === 'progress' || node.attrs.type === 'number')) {
        for (const key of ['min', 'max', 'step', 'value']) if (node.attrs[key] !== undefined && (!/^-?\d+(?:\.\d+)?$/.test(node.attrs[key]) || !Number.isFinite(Number(node.attrs[key])) || Math.abs(Number(node.attrs[key])) > 1e9)) diagnostic(diagnostics, node, 'INVALID_NUMBER', `${key} must be a finite number within +/-1e9.`);
        const min = numeric(node, 'min', 0), max = numeric(node, 'max', 100);
        if ((node.attrs.min !== undefined || node.type === 'slider' || node.type === 'progress') && (node.attrs.max !== undefined || node.type === 'slider' || node.type === 'progress') && min >= max) diagnostic(diagnostics, node, 'INVALID_RANGE', 'min must be less than max.');
        if (node.attrs.step !== undefined && Number(node.attrs.step) <= 0) diagnostic(diagnostics, node, 'INVALID_RANGE', 'step must be positive.');
        if (['slider', 'progress'].includes(node.type) && (numeric(node, 'value', min) < min || numeric(node, 'value', min) > max)) diagnostic(diagnostics, node, 'INVALID_RANGE', 'value must lie within the control range.');
    }
    for (const key of ['value', 'min', 'max']) if (['calendar', 'date'].includes(node.type) && node.attrs[key] !== undefined) {
        const value = node.attrs[key];
        const date = /^\d{4}-\d{2}-\d{2}$/.test(value) ? new Date(`${value}T00:00:00Z`) : null;
        if (!date || !Number.isFinite(date.getTime()) || date.toISOString().slice(0, 10) !== value) diagnostic(diagnostics, node, 'INVALID_DATE', `${key} must be a real ISO date (YYYY-MM-DD).`);
    }
    if (node.type === 'date' && node.attrs.min && node.attrs.max && node.attrs.min > node.attrs.max) diagnostic(diagnostics, node, 'INVALID_RANGE', 'Date min must not follow max.');
    validateLayout(node, diagnostics);
}

// Labels scanned from JSX or templates can carry HTML entities (You&apos;re, &times;).
// Decode them once here so cards and the designer show the text, not the markup.
const NAMED_ENTITIES = {
    amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0', times: '\u00d7', larr: '\u2190', rarr: '\u2192',
    uarr: '\u2191', darr: '\u2193', hellip: '\u2026', mdash: '\u2014', ndash: '\u2013', copy: '\u00a9', reg: '\u00ae',
    trade: '\u2122', laquo: '\u00ab', raquo: '\u00bb', lsquo: '\u2018', rsquo: '\u2019', ldquo: '\u201c', rdquo: '\u201d',
    middot: '\u00b7', bull: '\u2022', check: '\u2713', deg: '\u00b0', euro: '\u20ac', pound: '\u00a3'
};
export function decodeEntities(text) {
    return String(text ?? '').replace(/&(#x[0-9a-f]{1,6}|#[0-9]{1,7}|[a-z][a-z0-9]{1,8});/gi, (whole, name) => {
        if (name[0] === '#') {
            const code = name[1] === 'x' || name[1] === 'X' ? parseInt(name.slice(2), 16) : parseInt(name.slice(1), 10);
            return Number.isInteger(code) && code > 0 && code <= 0x10ffff && !(code >= 0xd800 && code <= 0xdfff) ? String.fromCodePoint(code) : whole;
        }
        return Object.hasOwn(NAMED_ENTITIES, name.toLowerCase()) ? NAMED_ENTITIES[name.toLowerCase()] : whole;
    });
}

export function parseWireframe(source) {
    const diagnostics = [], roots = [], path = [], ids = new Set();
    const empty = { type: 'screen', label: 'Wireframe', attrs: {}, children: [], line: 0, column: 1, id: 'wf-root' };
    const result = (screens = [], templates = [], sourceScreens = screens) => ({
        ...(screens[0] || empty), screens, templates, sourceScreens, diagnostics
    });
    if (typeof source !== 'string' || source.length > LIMIT.source) {
        diagnostic(diagnostics, null, 'SOURCE_LIMIT', `Source must be a string of at most ${LIMIT.source} characters.`);
        return result();
    }
    let count = 0;
    const lines = source.split(/\r?\n/);
    for (let index = 0; index < lines.length; index++) {
        const raw = lines[index];
        if (!raw.trim() || raw.trimStart().startsWith('#')) continue;
        const indent = raw.match(/^\s*/)[0];
        const depth = indent.length / 2;
        const node = { type: '', label: '', attrs: Object.create(null), children: [], line: index + 1, column: indent.length + 1, raw, id: `wf-l${index + 1}` };
        if (++count > LIMIT.nodes) { diagnostic(diagnostics, node, 'NODE_LIMIT', `Maximum ${LIMIT.nodes} source nodes.`); break; }
        if (!/^ *$/.test(indent) || !Number.isInteger(depth) || depth > path.length || depth > LIMIT.depth) {
            diagnostic(diagnostics, node, 'INDENTATION', `Use two spaces per level without skipped levels; maximum depth ${LIMIT.depth}.`);
            path.length = 0;
            continue;
        }
        path.length = depth;
        let tokens;
        try { tokens = tokenize(raw.trim()); }
        catch (error) { diagnostic(diagnostics, node, 'SYNTAX', error.message); continue; }
        const typeToken = tokens.shift();
        node.type = typeToken?.value;
        if (typeToken?.quotedLabel) diagnostic(diagnostics, node, 'SYNTAX', 'Component names cannot be quoted.');
        if (!types.has(node.type)) { diagnostic(diagnostics, node, 'UNKNOWN_COMPONENT', `Unknown component "${node.type}".`); continue; }
        let hasLabel = false;
        for (const { value: token, quotedLabel } of tokens) {
            const match = quotedLabel ? null : /^([A-Za-z][\w-]*)=(.*)$/.exec(token);
            if (match) {
                if (Object.hasOwn(node.attrs, match[1])) diagnostic(diagnostics, node, 'DUPLICATE_ATTRIBUTE', `Duplicate attribute "${match[1]}".`);
                node.attrs[match[1]] = match[2];
            } else if (!quotedLabel && booleanAttrs.has(token)) {
                if (Object.hasOwn(node.attrs, token)) diagnostic(diagnostics, node, 'DUPLICATE_ATTRIBUTE', `Duplicate attribute "${token}".`);
                node.attrs[token] = 'true';
            } else if (!hasLabel) { node.label = decodeEntities(token); hasLabel = true; }
            else diagnostic(diagnostics, node, 'SYNTAX', `Unexpected token "${token}"; quote labels containing spaces.`);
        }
        if ([node.label, ...Object.values(node.attrs)].some(value => value.length > LIMIT.label)) diagnostic(diagnostics, node, 'TEXT_LIMIT', `Labels and attribute values are limited to ${LIMIT.label} characters.`);
        if (/[\u0000-\u0008\u000b-\u001f\u007f\ud800-\udfff\ufffe\uffff]/u.test(raw)) diagnostic(diagnostics, node, 'CONTROL_CHARACTER', 'Control characters and invalid Unicode are not permitted.');
        validate(node, diagnostics);
        if (node.attrs.id) {
            if (ids.has(node.attrs.id)) diagnostic(diagnostics, node, 'DUPLICATE_ID', `Duplicate id "${node.attrs.id}".`);
            ids.add(node.attrs.id); node.id = `wf-id-${node.attrs.id}`;
        }
        const parent = path[depth - 1];
        if (['screen', 'template'].includes(node.type) && parent) diagnostic(diagnostics, node, 'STRUCTURE', `${node.type} must be at the root.`);
        if (parent && !containers.has(parent.type) && !['select', 'dropdown'].includes(parent.type)) diagnostic(diagnostics, node, 'LEAF_CHILDREN', `${parent.type} cannot contain children.`);
        if (node.type === 'form' && path.some(ancestor => ancestor.type === 'form')) diagnostic(diagnostics, node, 'STRUCTURE', 'Forms cannot be nested.');
        if (['select', 'dropdown'].includes(parent?.type) && node.type !== 'option') diagnostic(diagnostics, node, 'STRUCTURE', 'Select/dropdown children must be options.');
        if (node.type === 'option' && !['select', 'dropdown'].includes(parent?.type)) diagnostic(diagnostics, node, 'STRUCTURE', 'option must belong to select/dropdown.');
        if (node.type === 'column' && parent?.type !== 'table') diagnostic(diagnostics, node, 'STRUCTURE', 'column must belong to table.');
        if (parent?.type === 'table' && node.type !== 'column') diagnostic(diagnostics, node, 'STRUCTURE', 'table supports column declarations only.');
        if (node.type === 'content' && (!['screen', 'template'].includes(parent?.type) || !parent.attrs.uses)) diagnostic(diagnostics, node, 'STRUCTURE', 'content must directly belong to a screen/template with uses=.');
        if (node.type === 'slot' && path[0]?.type !== 'template') diagnostic(diagnostics, node, 'STRUCTURE', 'slot must be declared within a template.');
        (parent ? parent.children : roots).push(node);
        path.push(node);
    }
    function checkOptions(node) {
        if (['select', 'dropdown'].includes(node.type)) {
            const options = selectedOptions(node);
            if (options.filter(option => option.selected).length > 1) diagnostic(diagnostics, node, 'OPTION_SELECTION', 'Only one option may be selected.');
            if (node.attrs.value !== undefined && !options.some(option => option.value === node.attrs.value)) diagnostic(diagnostics, node, 'OPTION_SELECTION', 'value must match a declared option.');
        }
        node.children.forEach(checkOptions);
    }
    roots.forEach(checkOptions);
    const templates = roots.filter(node => node.type === 'template');
    const byName = new Map();
    for (const template of templates) {
        if (!template.label || byName.has(template.label)) diagnostic(diagnostics, template, 'TEMPLATE_NAME', 'Templates need unique nonempty names.');
        byName.set(template.label, template);
    }
    // Validate the complete dependency graph, even templates unused by a screen.
    const checked = new Set();
    function check(template, trail = []) {
        if (trail.includes(template)) { diagnostic(diagnostics, template, 'TEMPLATE_CYCLE', `Template cycle: ${[...trail, template].map(n => n.label).join(' -> ')}.`); return; }
        if (checked.has(template)) return;
        if (trail.length >= LIMIT.depth) { diagnostic(diagnostics, template, 'TEMPLATE_DEPTH', 'Template inheritance is too deep.'); return; }
        if (template.attrs.uses) {
            const base = byName.get(template.attrs.uses);
            if (!base) diagnostic(diagnostics, template, 'UNKNOWN_TEMPLATE', `Unknown template "${template.attrs.uses}".`);
            else check(base, [...trail, template]);
        }
        checked.add(template);
    }
    templates.forEach(template => check(template));
    let screens = roots.filter(node => node.type === 'screen');
    const loose = roots.filter(node => !['screen', 'template'].includes(node.type));
    if (screens.length && loose.length) loose.forEach(node => diagnostic(diagnostics, node, 'STRUCTURE', 'Place root controls inside a screen when declaring screens.'));
    else if (!screens.length) screens = [{ ...empty, children: loose }];
    if (diagnostics.some(d => d.severity === 'error')) return result(screens, templates);
    const sourceScreens = screens;
    let expanded = 0;
    const name = node => node.attrs.name || shown(node) || 'content';
    function copy(node, prefix, depth = 0) {
        if (++expanded > LIMIT.expanded || depth > LIMIT.depth) throw new Error('Expanded template size/depth exceeds the document limit.');
        return { ...node, attrs: { ...node.attrs }, id: `${prefix}-${node.id}`, children: node.children.map(child => copy(child, prefix, depth + 1)) };
    }
    function expand(node) {
        let children = [];
        if (node.attrs.uses && String(node.attrs.uses).toLowerCase() !== 'none') {
            const base = byName.get(node.attrs.uses);
            if (!base) { diagnostic(diagnostics, node, 'UNKNOWN_TEMPLATE', `Unknown template "${node.attrs.uses}".`); return node; }
            children = expand(base).children.map(child => copy(child, node.id));
        }
        const fills = new Map();
        for (const child of node.children.filter(child => child.type === 'content')) {
            if (fills.has(name(child))) diagnostic(diagnostics, child, 'DUPLICATE_CONTENT', `Duplicate content "${name(child)}".`);
            fills.set(name(child), child);
        }
        const slots = new Set();
        function fill(child) {
            if (child.type === 'slot') {
                const key = name(child);
                if (slots.has(key)) diagnostic(diagnostics, child, 'DUPLICATE_SLOT', `Duplicate slot "${key}".`);
                slots.add(key);
                if (fills.has(key)) child.children = fills.get(key).children.map(n => copy(n, node.id));
            }
            child.children.forEach(fill);
        }
        children.push(...node.children.filter(child => child.type !== 'content').map(child => copy(child, node.id)));
        children.forEach(fill);
        for (const [key, child] of fills) if (!slots.has(key)) diagnostic(diagnostics, child, 'UNKNOWN_SLOT', `Unknown slot "${key}".`);
        return { ...node, children };
    }
    try {
        // Also validate unused slot declarations and inheritance overrides.
        templates.forEach(template => expand(template));
        screens = screens.map(screen => expand(screen));
        function depthCheck(node, depth = 0) {
            if (depth > LIMIT.depth) throw new Error('Expanded template depth exceeds the document limit.');
            node.children.forEach(child => depthCheck(child, depth + 1));
        }
        screens.forEach(screen => depthCheck(screen));
    } catch (error) { diagnostic(diagnostics, null, 'EXPANSION_LIMIT', error.message); }
    return result(screens, templates, sourceScreens);
}

// Conservative glyph metrics, including wide Unicode glyphs. Hard-wrap long words
// too; SVG and HTML consume these same lines instead of relying on browser metrics.
function wrap(value, width, size = 13) {
    const lines = []; let line = '', used = 0;
    for (const c of String(value)) {
        const advance = size * (/[^\u0020-\u024f]/u.test(c) ? 1.1 : /[MW@#%]/.test(c) ? .95 : .64);
        if (line && used + advance > Math.max(1, width)) { lines.push(line); line = ''; used = 0; }
        line += c; used += advance;
    }
    if (line) lines.push(line);
    return lines;
}
const transparent = new Set(['screen', 'stack', 'row', 'grid', 'main', 'slot', 'content', 'section', 'nav', 'list', 'item', 'menu']);
const fields = new Set(['input', 'field', 'textarea', 'select', 'dropdown', 'date']);

function measure(node, available, diagnostics) {
    const compact = ['button', 'badge', 'avatar'].includes(node.type);
    const defaultWidth = compact ? Math.max(96, shown(node).length * 9 + 32) : node.type === 'form' ? Math.min(640, available) : available;
    const width = Math.min(available, numeric(node, 'width', defaultWidth));
    const defaultPadding = ['card', 'dialog', 'modal', 'sidebar', 'alert', 'toast', 'form'].includes(node.type) ? 24 : ['header', 'hero', 'footer'].includes(node.type) ? 16 : compact || ['column', 'tab'].includes(node.type) ? 12 : 0;
    const padding = Math.min(numeric(node, 'padding', defaultPadding), Math.max(0, (width - 80) / 2));
    const inner = Math.max(1, width - padding * 2), gap = numeric(node, 'gap', 20);
    if (node.type === 'calendar' && inner < 224) throw new Error(`Calendar needs at least 224px of inner width at source line ${node.line}.`);
    const lines = wrap(['screen', 'slot', 'content', 'divider', 'spacer'].includes(node.type) ? '' : shown(node), inner - (['checkbox', 'radio', 'toggle'].includes(node.type) ? 36 : 0), node.type === 'heading' ? 28 : 14);
    const titleHeight = lines.length * (node.type === 'heading' ? 36 : 20);
    const box = { node, x: 0, y: 0, width, height: 0, padding, lines, titleHeight, children: [] };
    let height = padding * 2 + titleHeight;
    if (containers.has(node.type) || node.type === 'table') {
        const start = padding + titleHeight + (titleHeight && node.children.length ? gap : 0);
        const horizontal = ['row', 'grid', 'table', 'tabs'].includes(node.type);
        const desired = node.type === 'grid' ? numeric(node, 'columns', 2) : Math.max(1, node.children.length);
        const columns = horizontal ? Math.max(1, Math.min(desired, Math.floor((inner + gap) / (100 + gap)))) : 1;
        const cellWidth = (inner - gap * (columns - 1)) / columns;
        let y = start, rowHeight = 0;
        node.children.forEach((child, index) => {
            if (index && index % columns === 0) { y += rowHeight + gap; rowHeight = 0; }
            const childBox = measure(child, cellWidth, diagnostics);
            childBox.x = padding + (index % columns) * (cellWidth + gap); childBox.y = y;
            rowHeight = Math.max(rowHeight, childBox.height);
            box.children.push(childBox);
        });
        height = y + rowHeight + padding;
        if (!node.children.length) height = Math.max(height, ['slot', 'content', 'screen', 'stack'].includes(node.type) ? 0 : 48);
    } else if (fields.has(node.type)) {
        const options = ['select', 'dropdown'].includes(node.type) ? selectedOptions(node) : [];
        const selected = options.find(option => option.selected) || options[0];
        box.valueLines = wrap((options.length ? selected.label : node.attrs.value) || node.attrs.placeholder || (['select', 'dropdown'].includes(node.type) ? 'Select...' : node.type === 'date' ? 'yyyy-mm-dd' : ''), inner - 32);
        if (node.attrs.type === 'password' && node.attrs.value) box.valueLines = wrap('•'.repeat(Math.min(node.attrs.value.length, 24)), inner - 32);
        height += (titleHeight ? 6 : 0) + Math.max(node.type === 'textarea' ? numeric(node, 'rows', 3) * 20 + 20 : 42, box.valueLines.length * 20 + 20);
    } else if (node.type === 'image' && node.attrs.asset) height = padding * 2 + Math.max(24, numeric(node, 'height', 120));
    else if (node.type === 'calendar') height += 196;
    else if (['chart', 'image'].includes(node.type)) height += 132;
    else if (['slider', 'progress'].includes(node.type)) height += 28;
    else if (node.type === 'avatar') height += 32;
    else if (node.type === 'divider') height = 1;
    else if (node.type === 'spacer') height = 24;
    else height = Math.max(height, ['checkbox', 'radio', 'toggle', 'avatar'].includes(node.type) ? 48 : node.type === 'button' ? 42 : 32);
    if (node.attrs.height !== undefined && Number(node.attrs.height) < height) diagnostic(diagnostics, node, 'HEIGHT_EXPANDED', `height=${node.attrs.height} expanded to ${Math.ceil(height)} to fit content.`, 'warning');
    box.height = Math.ceil(Math.max(height, numeric(node, 'height', 0)));
    if (box.height > LIMIT.height) throw new Error(`Layout exceeds ${LIMIT.height}px height at source line ${node.line}.`);
    return box;
}

function selectedOptions(node) {
    const options = node.children.map(child => ({ label: shown(child), value: child.attrs.value ?? shown(child), selected: enabled(child, 'selected') }));
    if (node.attrs.options) options.push(...node.attrs.options.split('|').map(label => ({ label, value: label })));
    if (node.attrs.value !== undefined) options.forEach(option => { option.selected = option.value === node.attrs.value; });
    return options;
}
const palette = { ink: '#182230', muted: '#596579', panel: '#f5f7fa', line: '#cbd2dc', background: '#ffffff', accent: '#253d63' };
const rect = (x, y, width, height, extra = '') => `<rect x="${x}" y="${y}" width="${Math.max(0, width)}" height="${Math.max(0, height)}" rx="6" ${extra}/>`;
const svgLines = (lines, x, y, size = 14, extra = '') => lines.map((line, i) => `<text x="${x}" y="${y + i * (size === 28 ? 36 : 20)}" font-size="${size}" ${extra}>${esc(line)}</text>`).join('');

function renderSVG(box, parentX = 0, parentY = 0, assetURLs = {}) {
    const { node, width: w, height: h, padding: p } = box;
    const x = parentX + box.x, y = parentY + box.y, t = node.type;
    const labelX = x + p + (['checkbox', 'radio', 'toggle'].includes(t) ? 36 : 0);
    const primary = t === 'button' && (enabled(node, 'primary') || node.attrs.variant === 'primary');
    let out = `<g id="${esc(node.id)}" data-type="${t}" data-line="${node.line}" data-x="${x}" data-y="${y}" data-width="${w}" data-height="${h}">`;
    if (containers.has(t) && !transparent.has(t)) out += rect(x, y, w, h, `fill="${palette.panel}" stroke="${palette.line}"`);
    if (['button', 'badge', 'tab', 'column'].includes(t)) out += rect(x, y, w, h, `fill="${primary ? palette.accent : palette.panel}" stroke="${primary ? palette.accent : palette.line}"`);
    if (t !== 'spacer' && !(t === 'image' && assetURLs[node.attrs.asset])) out += svgLines(box.lines, labelX, y + p + (t === 'heading' ? 28 : 15), t === 'heading' ? 28 : 14, `fill="${primary ? '#ffffff' : t === 'text' ? palette.muted : palette.ink}" font-weight="${t === 'heading' ? 650 : fields.has(t) || containers.has(t) || t === 'button' ? 500 : 400}"`);
    const cy = y + p + box.titleHeight + (box.titleHeight ? 6 : 0), cw = w - p * 2;
    if (fields.has(t)) {
        out += rect(x + p, cy, cw, h - (cy - y) - p, `fill="${palette.background}" stroke="${palette.line}"`);
        out += svgLines(box.valueLines, x + p + 12, cy + 26, 14, `fill="${node.attrs.value ? palette.ink : palette.muted}"`);
        if (['select', 'dropdown'].includes(t)) out += `<path d="M${x + w - p - 20} ${cy + 14} l5 5 l5 -5" fill="none" stroke="${palette.ink}"/>`;
        if (t === 'date') out += rect(x + w - p - 24, cy + 10, 16, 16, `fill="none" stroke="${palette.ink}"`);
    } else if (t === 'checkbox') {
        out += rect(x + p, y + p, 18, 18, `fill="none" stroke="${palette.ink}"`);
        if (enabled(node, 'checked')) out += `<path d="M${x + p + 3} ${y + p + 9} l5 5 l8 -10" fill="none" stroke="${palette.ink}"/>`;
    } else if (t === 'radio') {
        out += `<circle cx="${x + p + 9}" cy="${y + p + 9}" r="9" fill="none" stroke="${palette.ink}"/>`;
        if (enabled(node, 'checked')) out += `<circle cx="${x + p + 9}" cy="${y + p + 9}" r="4"/>`;
    } else if (t === 'toggle') out += rect(x + p, y + p, 34, 18, `fill="${enabled(node, 'checked') ? '#71717a' : '#27272a'}" stroke="${palette.line}"`) + `<circle cx="${x + p + (enabled(node, 'checked') ? 25 : 9)}" cy="${y + p + 9}" r="6"/>`;
    else if (['slider', 'progress'].includes(t)) {
        const min = numeric(node, 'min', 0), max = numeric(node, 'max', 100), fraction = (numeric(node, 'value', min) - min) / (max - min);
        out += rect(x + p, cy + 8, cw, 6, `fill="${palette.line}"`) + rect(x + p, cy + 8, cw * fraction, 6, `fill="${palette.ink}"`);
        if (t === 'slider') out += `<circle cx="${x + p + 6 + Math.max(0, cw - 12) * fraction}" cy="${cy + 11}" r="6"/>`;
    } else if (t === 'divider') out += `<path d="M${x} ${y} h${w}" stroke="${palette.line}"/>`;
    else if (t === 'calendar') {
        const calendar = calendarCells(node);
        out += svgLines([calendar.month], x + p, cy + 15);
        calendar.cells.forEach((value, index) => { out += svgLines([value], x + p + (index % 7) * cw / 7, cy + 40 + Math.floor(index / 7) * 22); });
    } else if (t === 'image' && assetURLs[node.attrs.asset]) {
        out += `<image href="${esc(assetURLs[node.attrs.asset])}" x="${x + p}" y="${y + p}" width="${cw}" height="${h - p * 2}" preserveAspectRatio="xMinYMid meet"><title>${esc(node.attrs.alt || shown(node))}</title></image>`;
    } else if (['image', 'chart'].includes(t)) {
        out += rect(x + p, cy, cw, 120, `fill="none" stroke="${palette.line}"`);
        out += `<path d="M${x + p} ${cy + (t === 'image' ? 0 : 120)} L${x + w - p} ${cy + 120}${t === 'image' ? ` M${x + p} ${cy + 120} L${x + w - p} ${cy}` : ''}" stroke="${palette.line}"/>`;
    } else if (t === 'avatar') out += `<circle cx="${x + w - 16}" cy="${y + h - 16}" r="12" fill="none" stroke="${palette.line}"/>`;
    else if (t === 'link') out += `<path d="M${x + p} ${y + p + box.titleHeight} h${Math.min(cw, shown(node).length * 8)}" stroke="${palette.muted}"/>`;
    if (t === 'draglist') out += `<text x="${x + w - 18}" y="${y + 17}">⠿</text>`;
    box.children.forEach(child => { out += renderSVG(child, x, y, assetURLs); });
    return out + '</g>';
}

function calendarCells(node) {
    // Fixed fallback makes preview output independent of the clock and timezone.
    const iso = node.attrs.value || '2024-01-01';
    const year = Number(iso.slice(0, 4)), month = Number(iso.slice(5, 7));
    const first = new Date(`${iso.slice(0, 7)}-01T00:00:00Z`).getUTCDay();
    const days = [31, year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0) ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1];
    return { month: iso.slice(0, 7), title: `${['January','February','March','April','May','June','July','August','September','October','November','December'][month - 1]} ${year}`, selected: Number(iso.slice(8,10)), cells: ['S', 'M', 'T', 'W', 'T', 'F', 'S', ...Array.from({ length: Math.ceil((first + days) / 7) * 7 }, (_, i) => i >= first && i < first + days ? String(i - first + 1) : '')] };
}

function renderHTML(box, assetURLs, standalone) {
    const { node, padding: p } = box, t = node.type, a = node.attrs;
    // SVG needs conservative line estimates. HTML must let the browser shape
    // and wrap actual words, particularly when the inspector is resized.
    const label = ['screen', 'slot', 'content', 'divider', 'spacer'].includes(t) ? '' : esc(shown(node));
    const controlId = `${node.id}-control`;
    const attrs = keys => keys.filter(key => a[key] !== undefined).map(key => ` ${key}="${esc(a[key])}"`).join('');
    const bools = ['disabled', 'required'].filter(key => enabled(node, key)).map(key => ` ${key}`).join('');
    const accessible = ` id="${esc(controlId)}" aria-label="${esc(shown(node) || t)}"${bools}`;
    const metadata = Object.entries(a).map(([key, value]) => ` data-wf-${key}="${esc(value)}"`).join('');
    const style = `left:${box.x}px;top:${box.y}px;width:${box.width}px;height:${box.height}px;padding:${p}px;--gap:${numeric(node, 'gap', 20)}px;--columns:${numeric(node, 'columns', 2)};--min-height:${numeric(node, 'height', 0)}px;--max-width:${box.width}px;`;
    const children = box.children.map(child => renderHTML(child, assetURLs, standalone)).join('');
    const navigation = url => !standalone && url.startsWith('/')
        ? `href="#${esc(url)}" data-preview-route="${esc(url)}"`
        : `href="${esc(url)}"`;
    let body = label ? `<div class="label${t === 'heading' ? ' heading' : ''}">${label}</div>` : '';
    const controlStyle = ` style="height:${Math.max(36, box.height - p * 2 - box.titleHeight - (box.titleHeight ? 6 : 0))}px"`;
    if (fields.has(t)) {
        body = `<label for="${esc(controlId)}" class="label">${label}</label>`;
        if (['select', 'dropdown'].includes(t)) body += `<select${accessible}${attrs(['name'])}${controlStyle}>${selectedOptions(node).map(option => `<option value="${esc(option.value)}"${option.selected ? ' selected' : ''}>${esc(option.label)}</option>`).join('')}</select>`;
        else if (t === 'textarea') body += `<textarea${accessible}${attrs(['name', 'placeholder', 'rows'])}${controlStyle}>${esc(a.value || '')}</textarea>`;
        else body += `<input${accessible} type="${t === 'date' ? 'date' : esc(a.type || 'text')}"${attrs(['name', 'value', 'placeholder', 'min', 'max', 'step'])}${controlStyle}>`;
    } else if (['checkbox', 'radio', 'toggle'].includes(t)) body = `<label class="choice"><input${accessible} type="${t === 'radio' ? 'radio' : 'checkbox'}"${t === 'toggle' ? ' role="switch"' : ''}${attrs(['name', 'value'])}${enabled(node, 'checked') ? ' checked' : ''}><span>${label}</span></label>`;
    else if (t === 'slider') body += `<input${accessible} type="range"${attrs(['name', 'min', 'max', 'step', 'value'])}>`;
    else if (t === 'progress') body += `<progress${accessible} max="${esc(a.max || '100')}" value="${esc(a.value || '0')}"></progress>`;
    else if (t === 'button') {
        const nav = a.href || a.route;
        if (nav) {
            body = `<a ${navigation(nav)} class="button-link"${enabled(node, 'active') ? ' aria-current="page"' : ''}>${label || 'Button'}</a>`;
        } else body = `<button${accessible} type="button">${label || 'Button'}</button>`;
    }
    else if (t === 'link') {
        const url = a.href || a.route || '#';
        body = `<a ${navigation(url)}${enabled(node, 'active') ? ' aria-current="page"' : ''}>${label || 'Link'}</a>`;
    } else if (t === 'calendar') {
        const calendar = calendarCells(node);
        body += `<div class="calendar-month">${calendar.title}</div><div class="calendar-days" role="group" aria-label="Calendar">${calendar.cells.map((value, i) => i < 7 || !value ? `<span>${value}</span>` : `<button type="button" aria-label="${calendar.month}-${value.padStart(2, '0')}"${Number(value) === calendar.selected ? ' aria-pressed="true"' : ''}${bools}>${value}</button>`).join('')}</div>`;
    } else if (t === 'divider') body = '<hr>';
    else if (t === 'spacer') body = '';
    else if (t === 'image') body = assetURLs[a.asset]
        ? `<img src="${esc(assetURLs[a.asset])}" alt="${esc(a.alt || shown(node) || 'Project image')}" style="display:block;width:100%;height:${box.height - p * 2}px;object-fit:contain;object-position:left center" referrerpolicy="no-referrer">`
        : body + `<div class="placeholder" role="img" aria-label="${esc(a.alt || shown(node) || 'Image placeholder')}">${a.asset ? 'Project image unavailable' : 'Image'}</div>`;
    else if (t === 'chart') body += '<div class="placeholder" role="img" aria-label="Empty chart">No data connected</div>';
    else if (t === 'avatar') body += `<span class="avatar">${esc((a.initials || shown(node) || '?').slice(0, 2))}</span>`;
    if (t === 'draglist') body += '<span class="handle" aria-label="Drag handle (static)">⠿</span>';
    const tag = { form: 'fieldset', nav: 'nav', main: 'main', sidebar: 'aside', header: 'header', footer: 'footer' }[t] || 'div';
    const role = { dialog: 'dialog', modal: 'dialog', table: 'table', column: 'columnheader', alert: 'alert', toast: 'status', list: 'list', draglist: 'list', item: 'listitem', menu: 'navigation' }[t];
    const plain = transparent.has(t) || (!containers.has(t) && !['badge', 'tab', 'column'].includes(t));
    return `<${tag} id="${esc(node.id)}" class="node ${plain ? 'plain' : ''} ${t}" data-type="${t}" ${node.projectShell ? 'data-project-shell' : `data-line="${node.line}"`}${metadata} style="${style}"${t === 'form' && enabled(node, 'disabled') ? ' disabled' : ''}${role ? ` role="${role}" aria-label="${esc(shown(node) || t)}"` : ''}>${body}${children}</${tag}>`;
}

function withProjectShell(page, stencilBase) {
    if (!page || !stencilBase?.shell || page.attrs.uses
        || ['backend', 'ajax', 'guidance'].includes(page.attrs.layer)) return page;
    const base = parseWireframe(`screen "Project shell"\n${stencilBase.shell}`);
    if (base.diagnostics.some(entry => entry.severity === 'error')) return page;
    const children = base.screens[0]?.children || [];
    const has = (node, type) => node.type === type ||
        (['screen', 'stack', 'row', 'grid', 'slot'].includes(node.type) && node.children.some(child => has(child, type)));
    const mark = node => ({ ...node, id: `project-shell-${node.id}`, projectShell: true, children: node.children.map(mark) });
    const header = children.find(node => node.type === 'header');
    const footer = children.find(node => node.type === 'footer');
    return { ...page, children: [
        ...(header && !has(page, 'header') ? [mark(header)] : []),
        ...page.children,
        ...(footer && !has(page, 'footer') ? [mark(footer)] : []),
    ] };
}

function stencilTheme(stencilBase) {
    const theme = stencilBase?.theme;
    if (!theme || !['font', 'displayFont'].every(key => /^[A-Za-z0-9][A-Za-z0-9 _-]{0,59}$/.test(theme[key] || ''))) return '';
    const keys = ['background', 'surface', 'ink', 'muted', 'line', 'accent', 'accentInk', 'header', 'headerInk', 'footer', 'footerInk'];
    if (!keys.every(key => /^#[\da-f]{6}$/i.test(theme[key] || ''))) return '';
    const faces = (Array.isArray(stencilBase.fonts) ? stencilBase.fonts : []).filter(face =>
        face && [theme.font, theme.displayFont].includes(face.family) &&
        [400, 500, 600, 700].includes(face.weight) &&
        /^data:font\/(?:woff2?|otf|ttf);base64,[A-Za-z0-9+/]+=*$/.test(face.url)
    ).map(face => `@font-face{font-family:"${face.family}";font-weight:${face.weight};src:url("${face.url}");font-display:swap}`).join('');
    const vars = keys.map(key => `--stencil-${key}:${theme[key]}`).join(';');
    return `${faces}
body.stencil-themed{${vars};background:var(--stencil-background);color:var(--stencil-ink);font-family:"${theme.font}",system-ui,sans-serif}
.stencil-themed :is(.sheet,.canvas){background:var(--stencil-background)}
.stencil-themed .canvas{border-color:var(--stencil-line)}
.stencil-themed :is(.node:not(.plain),.form,input,select,textarea,button){background:var(--stencil-surface);border-color:var(--stencil-line);outline-color:var(--stencil-line)}
.stencil-themed :is(.card,.dialog,.modal,.hero){background:var(--stencil-surface)!important}
.stencil-themed :is(.heading,.header>.label,.hero>.label,[data-type=heading]){font-family:"${theme.displayFont}",system-ui,sans-serif}
.stencil-themed .text{color:var(--stencil-muted)}
.stencil-themed :is(.button[data-wf-variant=primary],.button[data-wf-primary=true]) :is(button,.button-link){background:var(--stencil-accent);color:var(--stencil-accentInk);border-color:var(--stencil-accent)}
.stencil-themed :is(header,footer)[data-project-shell]{position:relative;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px 20px;padding:14px 18px;margin:0;outline:0;border-radius:0}
.stencil-themed header[data-project-shell]{background:var(--stencil-header)!important;color:var(--stencil-headerInk)}
.stencil-themed footer[data-project-shell]{background:var(--stencil-footer)!important;color:var(--stencil-footerInk)}
.stencil-themed header[data-type=header]:not(main header){background:var(--stencil-header);color:var(--stencil-headerInk)}
.stencil-themed footer[data-type=footer]:not(main footer){background:var(--stencil-footer);color:var(--stencil-footerInk)}
.stencil-themed [data-project-shell] :is(.label,nav,a){color:inherit}
.stencil-themed [data-project-shell] nav{display:flex;flex-wrap:wrap;gap:4px 12px;font-size:14px;width:auto!important;max-width:100%;margin:0!important}
.stencil-themed [data-project-shell] nav>.node{width:auto!important;margin:0}
.stencil-themed [data-project-shell] :is(a,.nav a){padding:5px 4px;color:inherit}
.stencil-themed [data-project-shell]>.label{font-size:18px;line-height:24px;font-weight:700;margin:0}
.stencil-themed .screen:has(>header[data-project-shell])>:is(.stack,.main):not([data-wf-padding]){padding:18px!important}
.stencil-themed .stencil-heading{position:absolute;inset:0;overflow:hidden;display:-webkit-box;-webkit-box-orient:vertical;
 -webkit-line-clamp:var(--stencil-lines);font-size:var(--stencil-size);font-weight:var(--stencil-weight);line-height:var(--stencil-leading);text-align:var(--stencil-align);text-wrap:balance}
.stencil-themed [data-type=heading]:has(>.stencil-heading)>i{visibility:hidden}`;
}

const css = `:root{color-scheme:light}
*{box-sizing:border-box;scrollbar-color:#a3adbc #f5f7fa;scrollbar-width:thin}
body{margin:0;background:${palette.background};color:${palette.ink};font:14px/20px -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;-webkit-font-smoothing:antialiased}
::selection{background:#dbe5f4;color:#182230}
.canvas{position:relative;min-height:100%;background:#fff;border:1px solid #e1e6ed;border-radius:14px;box-shadow:0 12px 30px rgba(24,34,48,.08);overflow:hidden}.node{position:absolute;min-width:0;border-radius:6px}
.node:not(.plain){background:${palette.panel};outline:1px solid ${palette.line}}
.card,.dialog,.modal{border-radius:12px}.label{display:block;overflow-wrap:anywhere}
.field>.label,.input>.label,.select>.label,.dropdown>.label,.textarea>.label,.date>.label{font-weight:500}
.form>.label,.card>.label,.section>.label,.dialog>.label,.modal>.label{font-size:18px;line-height:26px;font-weight:600;letter-spacing:-.015em}
.heading{font-size:28px;line-height:36px;font-weight:650;letter-spacing:-.025em}.text{color:${palette.muted}}
input,textarea,select,button,progress{font:inherit;color:inherit;background:white;border:1px solid ${palette.line};border-radius:6px;max-width:100%;accent-color:${palette.accent};caret-color:${palette.accent}}
input::placeholder,textarea::placeholder{color:${palette.muted};opacity:1}
input:not([type=checkbox]):not([type=radio]),textarea,select,progress{width:100%}
.label+input,.label+textarea,.label+select{margin-top:6px}input,textarea,select{padding:10px 12px}textarea{resize:none}
button{cursor:pointer;padding:10px 16px;font-weight:500;white-space:normal;overflow-wrap:anywhere}
.button:not([data-wf-padding]){padding:0!important}.button button{width:100%;height:100%;min-height:42px}
button:hover{background:#eef2f7}button:disabled,input:disabled,select:disabled,textarea:disabled{opacity:.5;cursor:not-allowed}
.button[data-wf-variant=primary] button,.button[data-wf-primary=true] button{background:${palette.accent};border-color:${palette.accent};color:white}
.button[data-wf-variant=primary] button:hover,.button[data-wf-primary=true] button:hover{background:#182c4a}
.choice{display:flex;align-items:flex-start;gap:18px}.choice input{flex:none;margin:1px 0;width:18px;height:18px;padding:0}
input[role=switch]{appearance:none;width:34px;height:18px;border-radius:12px;background:#cbd2dc}
input[role=switch]:checked{background:${palette.accent}}input[role=switch]:after{content:'';display:block;width:12px;height:12px;border-radius:50%;background:white;transform:translate(1px,1px)}input[role=switch]:checked:after{transform:translate(17px,1px)}
a{color:${palette.accent};text-underline-offset:3px}.calendar-days{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));grid-auto-rows:22px;text-align:center;font-variant-numeric:tabular-nums}.calendar-days button{padding:0;font-size:12px;border-color:transparent}
.placeholder{height:120px;border:1px dashed ${palette.line};color:${palette.muted};background:${palette.panel};display:grid;place-items:center}.avatar{display:inline-grid;place-items:center;background:#e5ebf3;border-radius:50%;width:32px;height:32px;font-weight:600}.handle{position:absolute;right:4px;top:0}hr{margin:0;border:0;border-top:1px solid ${palette.line}}:focus-visible{outline:2px solid ${palette.accent};outline-offset:3px}
fieldset.node{margin:0;border:0;min-inline-size:0}`;

// HTML is a responsive document, not an absolutely positioned copy of SVG.
// Keep the source's explicit sizes and spacing, but use intrinsic text height.
const flowCSS = `
.sheet{width:100%!important;max-width:var(--page-width);min-height:100%;margin-inline:auto;padding:32px!important;background:#f3f5f8}
.canvas{width:100%!important;height:auto!important}
.node{position:relative;left:auto!important;top:auto!important;width:100%!important;height:auto!important;min-height:var(--min-height)}
.node[data-wf-width],.form{max-width:var(--max-width)}
.form{background:#fff;border:1px solid #e1e6ed;border-radius:12px;box-shadow:0 4px 12px rgba(24,34,48,.05)}
.node>.node{margin-top:var(--gap)}.node>.node:first-child{margin-top:0}.node>.label+.node{margin-top:var(--gap)}
.heading{margin:0}.heading+.form,.heading+.section{margin-top:28px}
.header,.footer{display:flex;flex-wrap:wrap;align-items:center;gap:12px}
.hero{background:#e8eef6!important;border-radius:12px}
.hero>.label,.header>.label{font-size:22px;line-height:28px;font-weight:650}
.footer>.label{color:${palette.muted}}
.section{outline:1px dashed ${palette.line};border-radius:8px}
.button button,.button .button-link{max-width:100%;height:auto;overflow-wrap:anywhere}
.button,.badge,.avatar{width:fit-content!important;max-width:100%}.button button,.button .button-link{min-width:96px}.button .button-link{display:inline-flex;align-items:center;justify-content:center;height:100%;min-height:42px;padding:10px 16px;border:1px solid ${palette.line};border-radius:6px;background:white;text-decoration:none;color:inherit;font-weight:500}
.node[data-wf-width]:is(.button,.badge,.avatar){width:100%!important;max-width:min(100%,var(--max-width))}
.node[data-wf-width].button .button-link{width:100%}
.spacer{min-height:max(24px,var(--min-height))}.image,.chart{min-height:max(140px,var(--min-height))}.divider{min-height:1px}
.image[data-wf-asset]{min-height:var(--min-height)}
.row,.grid{display:grid;gap:var(--gap)}.row{grid-template-columns:repeat(auto-fit,minmax(min(100%,220px),1fr))}.grid{grid-template-columns:repeat(var(--columns),minmax(0,1fr))}
.node:is(.row,.stack):not(:has(>.node,>.label)){min-height:max(40px,var(--min-height))}
.row>.node,.grid>.node{margin:0}.row>.label,.grid>.label{grid-column:1/-1}
.row:has(>.button):not(:has(>.node:not(.button):not(.link))){display:flex;flex-wrap:wrap;gap:12px}
.nav,.menu{display:flex;align-items:center;flex-wrap:wrap;gap:8px}
.nav>.node,.menu>.node{width:auto!important;margin:0}.nav>.label,.menu>.label{font-weight:600;margin-right:auto}
.nav a,.menu a{display:block;padding:8px 12px;border-radius:6px;text-decoration:none;color:${palette.muted};font-weight:500}
.nav a:hover,.menu a:hover{background:#e9eef5;color:${palette.ink}}
.nav a[aria-current],.menu a[aria-current]{background:#e5ebf3;color:${palette.accent}}
.sidebar .nav,.sidebar .menu{align-items:stretch;flex-direction:column}.sidebar .nav>.node,.sidebar .menu>.node{width:100%!important}
.tabs{display:flex;flex-wrap:wrap;gap:4px;background:transparent!important;outline:0!important;border-radius:0;border-bottom:1px solid ${palette.line}}
.tabs>.tab{width:auto!important;margin:0;background:transparent;outline:0;border-radius:0;color:${palette.muted};padding:10px 14px!important}
.tabs>.tab[data-wf-active=true]{color:${palette.accent};box-shadow:inset 0 -2px ${palette.accent};font-weight:600}
.card,.dialog,.modal{background:white!important}.badge{font-size:12px;line-height:18px;padding:3px 8px!important;border-radius:4px}
.calendar{max-width:320px}.calendar-days{grid-auto-rows:36px;align-items:center;margin-top:12px}.calendar-days button{height:32px;min-width:32px}
.calendar-month{font-weight:600;margin-top:8px}.calendar-days button[aria-pressed=true]{background:${palette.accent};color:white}
@media(max-width:520px){.grid{grid-template-columns:1fr}.sheet{padding:16px!important}.canvas{border-radius:10px}input,textarea,select{font-size:16px}}
`;


const NEXT_STEPS = {
    UNKNOWN_ATTRIBUTE: 'Remove the unsupported attribute, or use link for navigation (href/route).',
    UNKNOWN_COMPONENT: 'Use a supported component name from the wireframe vocabulary.',
    INDENTATION: 'Indent with exactly two spaces per nesting level; do not skip levels.',
    SYNTAX: 'Quote labels that contain spaces; close all quotes.',
    STRUCTURE: 'Put screens/templates at the root; nest controls inside containers.',
    UNKNOWN_TEMPLATE: 'Declare the template before screens that use it, or fix uses=.',
    UNKNOWN_PAGE: 'Pick a page from the page list, or open All pages / Sitemap.',
    LAYOUT_LIMIT: 'Simplify the page layout or reduce nested height.',
    SOURCE_LIMIT: 'Split the wireframe into fewer screens or shorter labels.',
};

export function explainWireframeDiagnostics(diagnostics = []) {
    const errors = diagnostics.filter(d => d.severity === 'error');
    const warnings = diagnostics.filter(d => d.severity === 'warning');
    if (!errors.length && !warnings.length) return { headline: '', steps: [], lines: [] };
    const primary = errors[0] || warnings[0];
    const headline = errors.length
        ? (primary?.message || 'This page outline could not be drawn.')
        : 'Preview notes';
    const steps = [];
    for (const entry of errors.slice(0, 3)) {
        const tip = NEXT_STEPS[entry.code] || 'Fix the noted line, then reopen the page preview.';
        const where = entry.line ? `Line ${entry.line}: ` : '';
        steps.push(`${where}${entry.message} — ${tip}`);
    }
    if (!steps.length && warnings.length) steps.push(warnings[0].message);
    const lines = diagnostics.slice(0, 12).map(entry => {
        const where = entry.line ? `Line ${entry.line}: ` : '';
        return `${where}${entry.message}`;
    });
    return { headline, steps, lines, errorCount: errors.length, warningCount: warnings.length };
}

function invalidPreviewCopy(diagnostics) {
    const explained = explainWireframeDiagnostics(diagnostics);
    const title = explained.headline || 'This page outline could not be drawn.';
    const tip = explained.steps[0] || 'Open diagnostics below, fix the first error, then refresh the preview.';
    return { title, tip, explained };
}

const PREVIEW_ROUTE_BRIDGE = `document.addEventListener('click', event => {
    const link = event.target.closest('a[data-preview-route]');
    if (!link) return;
    event.preventDefault();
    window.parent.postMessage({ type: 'decisions-plan-route', route: link.dataset.previewRoute }, '*');
});`;
const PREVIEW_ROUTE_HASH = 'sha256-Rw4JOvKRX8OTjSnFYUTAK7NOPRcP3lf/c3nafkfNne8=';

// ---------------------------------------------------------------------------
// Layout rules (DSL v2). A screen with layout=v2 is a layout-faithful stencil of a real
// page: containers carry flow/columns/tracks/gap/align rules, nodes carry widths, margins,
// positions and repeat counts, and text and images are grey blocks. The browser lays it out
// with real flex/grid, so it matches the page it was read from. The base template sets
// the design defaults. Text geometry may specify fs (size), lh (line height) and fw (weight).
//   at768="key:value;..." overrides a node at the screen breakpoint (key:- unsets it);
//   show=desktop|mobile|auth|guest records when a node is visible.
// Every value is checked against a strict grammar before it reaches CSS.
const LAYOUT_ATTRS = 'w h grow span maxw minh ratio mar pad flow columns tracks gap rgap cgap wrap justify align self pos top right bottom left z fill line radius shadow lines tw fs lh fw bold ta tone approx clip rep items show at768 change spec'.split(' ');
const LAYOUT_BREAKPOINT = 768;
const LAYOUT_FILLS = { none: 'transparent', white: '#ffffff', light: '#f1f3f7', mid: '#e0e4ec', dark: '#5c6574', accent: '#98a2b3', image: '#d9dee6' };
const LAYOUT_BARS = { '': '#bcc3cf', muted: '#d5dae2', light: 'rgba(255,255,255,.8)', 'muted-light': 'rgba(255,255,255,.5)' };
const LAYOUT_ENUM = {
    flow: ['block', 'col', 'row', 'grid'], justify: ['start', 'center', 'end', 'between', 'around', 'evenly'],
    align: ['start', 'center', 'end', 'stretch', 'baseline'], self: ['start', 'center', 'end', 'stretch', 'baseline'],
    pos: ['static', 'abs', 'fixed', 'sticky'], fill: Object.keys(LAYOUT_FILLS), ta: ['left', 'center', 'right'],
    tone: ['dark', 'muted', 'light'], show: ['any', 'auth', 'guest', 'desktop', 'mobile'],
    change: ['existing', 'add', 'edit', 'remove'],
};
const LAYOUT_LEN = /^-?\d{1,5}(?:\.\d{1,2})?$/;
const LAYOUT_PCT = /^\d{1,3}(?:\.\d{1,2})?%$/;
const LAYOUT_VH = /^\d{1,3}d?vh$/;
const lengthOK = (value, { fill = false, negative = false, percent = true, vh = false } = {}) =>
    (fill && value === 'fill') || (vh && LAYOUT_VH.test(value) && Number(value.replace(/d?vh$/, '')) <= 300) ||
    (LAYOUT_LEN.test(value) && (negative || !value.startsWith('-')) && Math.abs(Number(value)) <= 20000) ||
    (percent && LAYOUT_PCT.test(value) && Number(value.slice(0, -1)) <= 100);
const spacingOK = (value, allowAuto) => { const parts = value.split(' '); return parts.length >= 1 && parts.length <= 4 && parts.every(part => (allowAuto && part === 'auto') || (/^-?\d{1,4}(?:\.\d)?$/.test(part) && (allowAuto || !part.startsWith('-')))); };
const tracksOK = value => { const parts = value.split(','); return parts.length >= 1 && parts.length <= 12 && parts.every(part => /^(?:\d{1,2}(?:\.\d{1,2})?fr|\d{1,5}(?:\.\d{1,2})?(?:px|%)?|auto)$/.test(part)); };

// Returns an error message, or '' when the value is fine.
function layoutValueError(key, value) {
    const bad = `${key}=${value} is not a valid layout value.`;
    switch (key) {
        case 'w': return lengthOK(value, { fill: true }) ? '' : bad;
        case 'h': case 'minh': return lengthOK(value, { vh: true }) ? '' : bad;
        case 'maxw': return lengthOK(value) ? '' : bad;
        case 'top': case 'right': case 'bottom': case 'left': return lengthOK(value, { negative: true, percent: false }) ? '' : bad;
        case 'z': return /^-?\d{1,4}$/.test(value) && Number(value) >= -10 && Number(value) <= 9999 ? '' : bad;
        case 'spec': return typeof value === 'string' && value.length <= 600 && !/[\u0000-\u001f\u007f]/.test(value) ? '' : 'spec must be plain text of at most 600 characters.';
        case 'items': return typeof value === 'string' && value.length <= 600 && !/[\u0000-\u001f\u007f]/.test(value) ? '' : 'items must be plain text of at most 600 characters.';
        case 'grow': return /^\d{1,2}(?:\.\d{1,2})?$/.test(value) ? '' : bad;
        case 'span': return /^(?:[1-9]|1[0-2])$/.test(value) ? '' : bad;
        case 'ratio': return /^\d{1,2}(?:\.\d{1,3})?$/.test(value) && Number(value) >= .05 && Number(value) <= 50 ? '' : bad;
        case 'mar': return spacingOK(value, true) ? '' : bad;
        case 'pad': return spacingOK(value, false) ? '' : bad;
        case 'columns': return /^(?:[1-9]|1[0-2])$/.test(value) ? '' : bad;
        case 'tracks': return tracksOK(value) ? '' : bad;
        case 'rgap': case 'cgap': case 'gap': return /^\d{1,3}(?:\.\d)?$/.test(value) && Number(value) <= 400 ? '' : bad;
        case 'radius': return /^\d{1,2}$/.test(value) ? '' : bad;
        case 'lines': return /^(?:[1-9]|[1-5]\d|60)$/.test(value) ? '' : bad;
        case 'tw': return /^\d{1,3}(?:\.\d)?$/.test(value) && Number(value) >= 1 && Number(value) <= 100 ? '' : bad;
        case 'fs': case 'lh': return /^\d{1,3}$/.test(value) && Number(value) >= 6 && Number(value) <= 200 ? '' : bad;
        case 'fw': return /^(?:[1-9]\d{0,2}|1000)$/.test(value) ? '' : bad;
        case 'rep': return /^[1-9]\d{0,2}$/.test(value) && Number(value) <= 200 ? '' : bad;
        case 'line': return /^(?!.*(.).*\1)[trbl]{1,4}$/.test(value) ? '' : bad;
        case 'wrap': case 'shadow': case 'bold': case 'approx': case 'clip': return ['true', 'false'].includes(value) ? '' : bad;
        default: return LAYOUT_ENUM[key]?.includes(value) ? '' : bad;
    }
}

function parseOverrides(text) {
    const out = {};
    for (const part of String(text || '').split(';')) {
        const at = part.indexOf(':');
        if (at < 1) continue;
        out[part.slice(0, at).trim()] = part.slice(at + 1).trim();
    }
    return out;
}

function validateLayout(node, diagnostics) {
    for (const key of LAYOUT_ATTRS) {
        const value = node.attrs[key];
        if (value === undefined || key === 'at768') continue;
        const message = layoutValueError(key, value);
        if (message) diagnostic(diagnostics, node, 'INVALID_LAYOUT', message);
    }
    if (node.attrs.at768 !== undefined) {
        const overrides = parseOverrides(node.attrs.at768);
        if (!Object.keys(overrides).length) diagnostic(diagnostics, node, 'INVALID_LAYOUT', 'at768 needs key:value pairs separated by ;.');
        for (const [key, value] of Object.entries(overrides)) {
            if (!LAYOUT_ATTRS.includes(key) || ['at768', 'rep', 'show', 'approx'].includes(key)) diagnostic(diagnostics, node, 'INVALID_LAYOUT', `at768 cannot set "${key}".`);
            else if (value !== '-') { const message = layoutValueError(key, value); if (message) diagnostic(diagnostics, node, 'INVALID_LAYOUT', `at768 ${message}`); }
        }
    }
    if (node.type === 'screen') {
        if (node.attrs.layout !== undefined && node.attrs.layout !== 'v2') diagnostic(diagnostics, node, 'INVALID_LAYOUT', 'layout must be v2.');
        if (node.attrs.breakpoint !== undefined && (node.attrs.layout !== 'v2' || !/^\d{3,4}$/.test(node.attrs.breakpoint) || Number(node.attrs.breakpoint) < 240 || Number(node.attrs.breakpoint) > 4000)) {
            diagnostic(diagnostics, node, 'INVALID_LAYOUT', 'breakpoint must be 240 to 4000 on a layout=v2 screen.');
        }
        if (node.attrs.vw !== undefined && !(/^\d{3,4}$/.test(node.attrs.vw) && Number(node.attrs.vw) >= 240 && Number(node.attrs.vw) <= 4000)) diagnostic(diagnostics, node, 'INVALID_LAYOUT', 'vw must be 240 to 4000.');
        if (node.attrs.ph !== undefined && !(/^\d{3,5}$/.test(node.attrs.ph) && Number(node.attrs.ph) >= 100 && Number(node.attrs.ph) <= 60000)) diagnostic(diagnostics, node, 'INVALID_LAYOUT', 'ph must be 100 to 60000.');
        if (node.attrs.note !== undefined && (node.attrs.note.length > 160 || /[\u0000-\u001f\u007f]/.test(node.attrs.note))) diagnostic(diagnostics, node, 'INVALID_LAYOUT', 'note must be plain text of at most 160 characters.');
        if (node.attrs.bg !== undefined && !Object.hasOwn(LAYOUT_FILLS, node.attrs.bg)) diagnostic(diagnostics, node, 'INVALID_LAYOUT', 'bg must be a fill name.');
    }
}

const lenCSS = value => value === 'fill' ? '100%' : /(?:%|d?vh)$/.test(value) ? value : `${value}px`;
const spaceCSS = value => value.split(' ').map(part => part === 'auto' ? 'auto' : `${part}px`).join(' ');
const JUSTIFY_CSS = { start: 'flex-start', center: 'center', end: 'flex-end', between: 'space-between', around: 'space-around', evenly: 'space-evenly' };
const ALIGN_CSS = { start: 'flex-start', center: 'center', end: 'flex-end', stretch: 'stretch', baseline: 'baseline' };
const LAYOUT_RESET = { display: 'block', width: 'auto', height: 'auto', 'max-width': 'none', 'min-height': '0', margin: '0', padding: '0', flex: '0 1 auto', 'grid-column': 'auto', position: 'relative', top: 'auto', right: 'auto', bottom: 'auto', left: 'auto', 'z-index': 'auto', 'aspect-ratio': 'auto' };
const SEMANTIC_OUTLINE = new Set(['header', 'nav', 'main', 'sidebar', 'footer', 'section', 'form', 'hero', 'card', 'dialog']);

// Declarations for one node, from its (possibly overridden) attributes.
function layoutDeclarations(node, props, parentFlow, leaf) {
    const d = {};
    const type = node.type;
    const flow = props.flow || (type === 'row' ? 'row' : type === 'grid' ? 'grid' : 'block');
    d['box-sizing'] = 'border-box';
    d.position = 'relative';
    d['min-width'] = '0';
    const pos = props.pos;
    const semanticZ = (type, pos) => {
        if (props.z !== undefined) return String(props.z);
        if (type === 'dialog') return '50';
        if (type === 'header' || type === 'nav') return pos === 'fixed' || pos === 'sticky' ? '40' : '20';
        if (type === 'footer') return pos === 'fixed' || pos === 'sticky' ? '30' : '10';
        if (pos === 'fixed') return '35';
        if (pos === 'sticky') return '10';
        return '1';
    };
    if (pos === 'abs' || pos === 'fixed') {
        d.position = 'absolute';
        if (props.bottom !== undefined) d.bottom = `${props.bottom}px`;
        if (props.top !== undefined || props.bottom === undefined) d.top = `${props.top || 0}px`;
        if (props.right !== undefined) d.right = `${props.right}px`;
        if (props.left !== undefined || props.right === undefined) d.left = `${props.left || 0}px`;
        d['z-index'] = semanticZ(type, pos);
        if (props.w && props.w !== 'fill') { d.width = lenCSS(props.w); d['max-width'] = '100%'; }
        else if (props.w === 'fill') d.width = '100%';
        if (props.h) d.height = lenCSS(props.h);
    } else {
        if (pos === 'sticky') {
            d.position = 'sticky';
            if (props.bottom !== undefined) d.bottom = `${props.bottom}px`;
            if (props.top !== undefined || props.bottom === undefined) d.top = `${props.top || 0}px`;
            d['z-index'] = semanticZ(type, pos);
            if (!props.fill && (type === 'header' || type === 'nav' || type === 'footer')) d.background = '#ffffff';
        } else if (props.z !== undefined) {
            d['z-index'] = String(props.z);
        }
        if (props.w) d.width = lenCSS(props.w);
        if (props.w && props.w !== 'fill') d['max-width'] = '100%';
        if (props.grow) { d.flex = `${props.grow} 1 0%`; }
        else if (parentFlow === 'row' && !props.w) d.flex = '0 1 auto';
        if (props.span && parentFlow === 'grid') d['grid-column'] = `span ${props.span}`;
        if (props.h) d.height = lenCSS(props.h);
        if (props.mar) d.margin = spaceCSS(props.mar);
        if (props.self) d['align-self'] = ALIGN_CSS[props.self];
    }
    if (props.maxw) d['max-width'] = lenCSS(props.maxw);
    if (props.minh) d['min-height'] = lenCSS(props.minh);
    if (props.clip === 'true') { d.overflow = 'hidden'; d['min-height'] = '0'; d['flex-shrink'] = '0'; }
    if (props.ratio) {
        d['aspect-ratio'] = props.ratio;
        if (!props.w) d.width = '100%';
    }
    if (props.pad) d.padding = spaceCSS(props.pad);
    if (props.fill) d.background = (pos === 'abs' && props.bottom !== undefined && props.fill === 'light') ? 'rgba(241,243,247,0.88)' : LAYOUT_FILLS[props.fill];
    if (props.line) {
        const sides = { t: 'top', r: 'right', b: 'bottom', l: 'left' };
        for (const letter of props.line) d[`border-${sides[letter]}`] = '1px solid #cdd3de';
    }
    if (props.radius) {
        d['border-radius'] = `${props.radius}px`;
        if (!leaf && (props.shadow === 'true' || props.line)) {
            d.overflow = 'hidden';
            d.isolation = 'isolate';
        }
    }
    if (!leaf && !pos && (type === 'card' || type === 'section' || type === 'main' || props.shadow === 'true')) {
        d.isolation = 'isolate';
    }
    if (props.shadow === 'true') d['box-shadow'] = '0 2px 8px rgba(24,34,48,.12)';
    if (!leaf) {
        if (flow === 'block') d.display = 'flow-root';
        else if (flow === 'grid') {
            d.display = 'grid';
            d['grid-template-columns'] = props.tracks ? props.tracks.split(',').map(t => /^\d+(?:\.\d+)?$/.test(t) ? `${t}px` : t === 'auto' ? 'auto' : t).map(t => /fr$/.test(t) ? `minmax(0,${t})` : t).join(' ') : `repeat(${props.columns || 2},minmax(0,1fr))`;
        } else {
            d.display = 'flex'; d['flex-direction'] = flow === 'col' ? 'column' : 'row';
            if (props.wrap === 'true' && (flow === 'row' || props.h)) d['flex-wrap'] = 'wrap';
        }
        const rowGap = props.rgap ?? props.gap, colGap = props.cgap ?? props.gap;
        if (flow !== 'block') {
            if (rowGap) d['row-gap'] = `${rowGap}px`;
            if (colGap) d['column-gap'] = `${colGap}px`;
            if (props.justify) d['justify-content'] = JUSTIFY_CSS[props.justify];
            if (props.align) d['align-items'] = ALIGN_CSS[props.align];
        }
    } else d.display = 'block';
    return d;
}

function leafInner(node, props, surface = '', parentFlow = '') {
    const type = node.type;
    const fs = Number(props.fs || (type === 'heading' ? 20 : 14)), lh = Number(props.lh || Math.round(fs * 1.4));
    const fw = props.fw || (type === 'heading' || props.bold === 'true' ? 600 : 400);
    // Grey bars approximate the visual density of the configured font weight when no text label exists.
    const thickness = props.fw ? .5 + (Number(props.fw) - 400) * .0004
        : type === 'heading' || props.bold === 'true' ? .62 : .5;
    const bar = Math.max(4, Math.round(fs * thickness));
    const ink = props.fw ? Math.min(bar, lh) : bar;
    const gap = Math.max(0, Math.round((lh - ink) / 2));
    // Text & bars read against the surface they sit on: light on a dark or accent fill, dark/muted elsewhere.
    const onDark = surface === 'dark' || surface === 'accent';
    const tone = onDark ? (props.tone === 'muted' ? 'muted-light' : 'light') : (props.tone === 'light' ? '' : props.tone || '');
    const color = type === 'heading' && !tone ? '#9aa3b2' : LAYOUT_BARS[tone];
    const textInk = onDark
        ? (props.tone === 'muted' ? 'rgba(255,255,255,.72)' : '#ffffff')
        : (props.tone === 'muted' ? '#64748b' : type === 'link' ? '#2563eb' : '#1e293b');
    const label = shown(node);
    const linkLooksLikeButton = type === 'link' && Boolean(props.fill || props.line || (props.radius && props.pad));
    if (['text', 'heading', 'link'].includes(type) && !linkLooksLikeButton) {
        if (label) {
            const align = props.ta ? `text-align:${props.ta};` : '';
            const deco = type === 'link' ? 'text-decoration:underline;text-underline-offset:2px;' : '';
            const nowrap = (parentFlow === 'row' && (!props.lines || Number(props.lines) === 1)) ? 'white-space:nowrap;' : 'overflow-wrap:anywhere;';
            return {
                style: props.h ? 'display:flex;align-items:center;' : '',
                inner: `<span style="display:block;width:100%;font-size:${fs}px;line-height:${lh}px;font-weight:${fw};color:${textInk};${align}${deco}${nowrap}">${esc(label)}</span>`,
            };
        }
        const lines = Number(props.lines || 1);
        const width = props.tw ? `${props.tw}%` : '100%';
        const auto = props.ta === 'center' ? 'margin-inline:auto;' : props.ta === 'right' ? 'margin-left:auto;' : '';
        const rule = `repeating-linear-gradient(to bottom,transparent 0,transparent ${gap}px,${color} ${gap}px,${color} ${gap + ink}px,transparent ${gap + ink}px,transparent ${lh}px)`;
        return { style: props.h ? 'display:flex;align-items:center;' : '', inner: `<i style="display:block;flex:none;width:${width};height:${lines * lh}px;background:${rule};border-radius:2px;${auto}"></i>` };
    }
    if (type === 'button' || linkLooksLikeButton) {
        const isPrimary = !props.fill && node.attrs.variant === 'primary';
        const btnFill = props.fill
            ? (props.line ? '' : 'border:1px solid rgba(15,23,42,.12);')
            : (isPrimary ? 'background:#2563eb;border:1px solid #2563eb;' : 'background:#ffffff;border:1px solid #cbd5e1;');
        const btnInk = (props.fill === 'dark' || props.fill === 'accent' || isPrimary) ? '#ffffff' : '#0f172a';
        if (label) {
            return {
                style: `display:inline-flex!important;align-items:center;justify-content:center;padding:6px 14px;${btnFill}border-radius:${props.radius ? props.radius : 6}px;box-shadow:0 1px 2px rgba(15,23,42,.06);`,
                inner: `<span style="font-size:${Math.min(fs, 15)}px;line-height:1.25;font-weight:${Math.max(Number(fw), 600)};color:${btnInk};white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">${esc(label)}</span>`,
            };
        }
        const tw = props.tw || 50;
        return { style: `display:inline-flex!important;align-items:center;justify-content:center;${btnFill}border-radius:${props.radius ? props.radius : 6}px;`,
            inner: `<i style="display:block;width:${tw}%;height:${bar}px;border-radius:2px;background:${props.fill === 'dark' || props.fill === 'accent' ? LAYOUT_BARS.light : LAYOUT_BARS['']}"></i>` };
    }
    if (['input', 'textarea', 'select'].includes(type)) {
        const tail = type === 'select' ? '<i style="position:absolute;right:12px;top:50%;width:8px;height:8px;margin-top:-5px;border-right:2px solid #94a3b8;border-bottom:2px solid #94a3b8;transform:rotate(45deg)"></i>' : '';
        if (label) {
            return {
                style: `display:flex!important;align-items:${type === 'textarea' ? 'flex-start' : 'center'};padding:${type === 'textarea' ? '8px 12px' : '0 12px'};min-height:${type === 'textarea' ? '72px' : '36px'};background:#fff;border:1px solid #cbd5e1;border-radius:${props.radius || 4}px;`,
                inner: `<span style="font-size:13px;color:#64748b;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(label)}</span>${tail}`,
            };
        }
        return { style: `background:#fff;border:1px solid #cdd3de;border-radius:${props.radius || 4}px;`, inner: `<i style="position:absolute;left:12px;top:${type === 'textarea' ? 14 : '50%'};${type === 'textarea' ? '' : 'margin-top:-' + Math.round(bar / 2) + 'px;'}width:38%;height:${bar}px;border-radius:2px;background:#d5dae2"></i>${tail}` };
    }
    if (['checkbox', 'radio'].includes(type)) return { style: `width:${props.w && props.w !== 'fill' ? '' : '18px;'}height:${props.h || 18}px;border:1px solid #bcc3cf;border-radius:${type === 'radio' ? '50%' : '3px'};background:#fff;`, inner: '' };
    if (type === 'image') {
        const cross = 'linear-gradient(to top right,transparent calc(50% - .6px),#c3cad6 50%,transparent calc(50% + .6px)),linear-gradient(to bottom right,transparent calc(50% - .6px),#c3cad6 50%,transparent calc(50% + .6px))';
        return { style: `background-color:${props.fill ? LAYOUT_FILLS[props.fill] : '#e4e8ee'};background-image:${cross};`, inner: '' };
    }
    if (type === 'divider') return { style: 'height:1px;background:#cdd3de;', inner: '' };
    return { style: props.approx === 'true' ? 'outline:1px dashed #cdd3de;outline-offset:-1px;' : '', inner: '' };
}

const LAYOUT_LEAVES = new Set(['text', 'heading', 'link', 'button', 'input', 'textarea', 'select', 'checkbox', 'radio', 'image', 'divider', 'badge', 'avatar', 'field', 'date', 'slider', 'progress', 'chart', 'toggle', 'calendar', 'column', 'option', 'spacer']);
const LAYOUT_NODE_LIMIT = 4000;
const THEME_COLOURS = { '#ffffff': 'background', '#f1f3f7': 'surface', '#e0e4ec': 'surface', '#5c6574': 'header',
    '#98a2b3': 'accent', '#d9dee6': 'line', '#cdd3de': 'line', '#bcc3cf': 'muted', '#9aa3b2': 'ink' };
const themedLayoutColours = css => css.replace(/#[\da-f]{6}\b/gi, colour =>
    Object.hasOwn(THEME_COLOURS, colour) ? `var(--stencil-${THEME_COLOURS[colour]},${colour})` : colour);

function layoutRender(page, { responsive, prefix, themed = false, standalone = false }) {
    const breakpoint = numeric(page, 'breakpoint', LAYOUT_BREAKPOINT);
    const compact = `@media(max-width:${breakpoint}px)`;
    const wide = page.attrs.breakpoint === undefined
        ? `@media(min-width:${breakpoint + 1}px)`
        : `@media(width>${breakpoint}px)`;
    const rules = [];
    let counter = 0, emitted = 0;
    const cls = n => `${prefix}${n}`;
    const declText = map => Object.entries(map).map(([k, v]) => `${k}:${v}`).join(';');
    function walk(node, parentFlow, isRoot, surface = '') {
        if (++emitted > LAYOUT_NODE_LIMIT) throw new Error('Layout has too many nodes to draw.');
        const base = { ...node.attrs };
        const show = base.show;
        const leaf = !node.children.length && (LAYOUT_LEAVES.has(node.type) || node.type === 'box');
        if (!responsive && show === 'mobile') return '';
        const over = responsive && base.at768 ? parseOverrides(base.at768) : null;
        const merged = over ? { ...base } : null;
        if (over) for (const [key, value] of Object.entries(over)) { if (value === '-') delete merged[key]; else merged[key] = value; }
        const id = counter++;
        const name = cls(id);
        const flow = base.flow || (node.type === 'row' ? 'row' : node.type === 'grid' ? 'grid' : 'block');
        const decls = layoutDeclarations(node, isRoot ? { ...base, w: undefined, mar: undefined, pos: undefined } : base, parentFlow, leaf);
        const here = base.fill && base.fill !== 'none' ? base.fill : surface;
        const extra = leaf ? leafInner(node, base, here, parentFlow) : { style: '', inner: '' };
        const change = base.change && base.change !== 'existing' ? base.change : '';
        const spec = base.spec || '';
        const changeStyle = change === 'add'
            ? 'outline:2px dashed #16a34a;outline-offset:2px;background-color:rgba(34,197,94,.08);'
            : change === 'edit'
                ? 'outline:2px dashed #d97706;outline-offset:2px;background-color:rgba(245,158,11,.08);'
                : change === 'remove'
                    ? 'outline:2px dashed #dc2626;outline-offset:2px;opacity:.55;'
                    : '';
        const outline = changeStyle || (SEMANTIC_OUTLINE.has(node.type) && !base.fill && !base.line && !isRoot ? 'outline:1px dashed #e3e7ee;outline-offset:-1px;' : '');
        const heading = themed && node.type === 'heading' && !node.projectShell && shown(node);
        const typeRules = props => `--stencil-size:${props.fs || 14}px;--stencil-leading:${props.lh || Math.round((props.fs || 14) * 1.4)}px;--stencil-lines:${props.lines || 1};--stencil-align:${props.ta || 'left'};--stencil-weight:${props.fw || (props.bold === 'true' ? 700 : 400)}`;
        const rootFloor = isRoot && (node.children.some(c => c.type === 'footer') || base.minh === '100vh') && flow === 'block'
            ? 'display:flex;flex-direction:column;min-height:100vh;' : '';
        let css = `.${name}{${declText(decls)};${rootFloor}${extra.style}${outline}${heading ? typeRules(base) : ''}}`;
        if (over) {
            const next = layoutDeclarations(node, isRoot ? { ...merged, w: undefined, mar: undefined, pos: undefined } : merged, parentFlow, leaf);
            const delta = {};
            for (const key of new Set([...Object.keys(decls), ...Object.keys(next)])) {
                if (decls[key] !== next[key]) delta[key] = next[key] ?? LAYOUT_RESET[key] ?? 'initial';
            }
            if (Object.keys(delta).length) css += `${compact}{.${name}{${declText(delta)}}}`;
            if (heading) css += `${compact}{.${name}{${typeRules(merged)}}}`;
            const weightedTextChanges = (base.fw || merged.fw) && ['text', 'heading', 'link'].includes(node.type)
                && ['fs', 'lh', 'fw', 'bold', 'lines'].some(key => merged[key] !== base[key]);
            if (leaf && (merged.lines !== base.lines || merged.tw !== base.tw || weightedTextChanges)) {
                // Match the actual leaf element. Labelled text uses a span, placeholders use an i.
                const phone = leafInner(node, merged, here);
                let barStyle = phone.inner.match(/style="([^"]*)"/)?.[1] || '';
                const tag = phone.inner.startsWith('<span ') ? 'span' : 'i';
                if (tag === 'span') {
                    barStyle = barStyle.replace(/(^|;)((?:font-size|line-height|font-weight|white-space|overflow-wrap):[^;]+)/g, '$1$2!important');
                } else if (weightedTextChanges) {
                    // Dimensions and gradient in the desktop inline style win over normal rules.
                    barStyle = barStyle.replace(/(^|;)((?:height|background):[^;]+)/g, '$1$2!important');
                }
                css += `${compact}{.${name}{${phone.style}}.${name}>${tag}{${barStyle}}}`;
            }
        }
        if (responsive && show === 'desktop') css += `${compact}{.${name}{display:none!important}}`;
        if (responsive && show === 'mobile') css += `${wide}{.${name}{display:none!important}}`;
        rules.push(css);
        const kids = leaf ? '' : node.children.map(child => walk(child, flow, false, here)).join('');
        const copies = Math.max(1, Number(base.rep || 1));
        const tag = { header: 'header', nav: 'nav', main: 'main', sidebar: 'aside', footer: 'footer', form: 'div' }[node.type] || 'div';
        const label = shown(node);
        const attrs = ` class="node ${name}" data-line="${node.line}"${show && show !== 'any' ? ` data-show="${esc(show)}"` : ''} data-type="${esc(node.type)}"${node.projectShell ? ' data-project-shell' : ''}${change ? ` data-change="${esc(change)}"` : ''}${spec ? ` data-spec="${esc(spec)}" title="${esc(spec)}"` : ''}${label && leaf ? ` data-label="${esc(label.slice(0, 80))}"` : ''}${node.attrs.route && leaf ? ` data-route="${esc(node.attrs.route)}"` : ''}`;
        const route = node.attrs.route;
        const badgeText = change === 'add' ? 'New' : change === 'edit' ? 'Changed' : change === 'remove' ? 'Remove' : '';
        const badgeBg = change === 'add' ? '#16a34a' : change === 'edit' ? '#d97706' : '#dc2626';
        const badges = (badgeText || spec)
            ? `<span style="position:absolute;top:-9px;right:4px;z-index:5;display:inline-flex;gap:3px;pointer-events:none;">${badgeText ? `<em style="font-style:normal;font-size:9px;font-weight:700;line-height:1;padding:2px 5px;border-radius:3px;background:${badgeBg};color:#fff;">${badgeText}</em>` : ''}${spec ? `<em style="font-style:normal;font-size:9px;font-weight:700;line-height:1;padding:2px 5px;border-radius:3px;background:#2563eb;color:#fff;" title="${esc(spec)}">Spec</em>` : ''}</span>`
            : '';
        const content = node.projectShell
            ? (node.type === 'link' && route
                ? `<a href="${standalone ? esc(route) : '#'+esc(route)}"${standalone ? '' : ` data-preview-route="${esc(route)}"`}>${esc(label)}</a>`
                : label ? `<span class="label">${esc(label)}</span>` : '')
            : (themed ? themedLayoutColours(extra.inner) : extra.inner) + (heading ? `<span class="stencil-heading">${esc(label)}</span>` : '');
        const one = `<${tag}${attrs}>${badges}${content}${kids}</${tag}>`;
        if (copies === 1) return one;
        // Repeated items share one rule set; each copy is its own element.
        const itemLabels = base.items ? base.items.split('|').map(s => s.trim()).filter(Boolean) : [];
        if (itemLabels.length > 1) {
            const findPrimaryLabel = (n, allowImage = false) => {
                if ((allowImage || n.type !== 'image') && shown(n)) return shown(n);
                for (const c of n.children || []) {
                    const found = findPrimaryLabel(c, allowImage);
                    if (found) return found;
                }
                return '';
            };
            const firstLabel = label || findPrimaryLabel(node, false) || findPrimaryLabel(node, true);
            if (firstLabel) {
                const escapedFirst = esc(firstLabel);
                const out = [];
                for (let i = 0; i < copies; i++) {
                    const next = itemLabels[i];
                    if (!next || next === firstLabel) {
                        out.push(one);
                    } else {
                        const escapedNext = esc(next);
                        out.push(
                            one
                                .replaceAll(`>${escapedFirst}<`, `>${escapedNext}<`)
                                .replaceAll(`data-label="${escapedFirst}"`, `data-label="${escapedNext}"`)
                        );
                    }
                }
                return out.join('');
            }
        }
        return one.repeat(copies);
    }
    const root = walk(page, 'block', true);
    return { css: rules.join(''), html: root };
}

let layoutRenderCount = 0;
function renderLayoutScreen(page, title, { standalone, interactive, baseCss, theme }) {
    const diagnostics = [];
    const vw = Number(page.attrs.vw || 1440), ph = Number(page.attrs.ph || 900);
    const bg = LAYOUT_FILLS[page.attrs.bg || 'white'];
    const safeTitle = String(page.label || title || 'Wireframe').slice(0, LIMIT.label);
    let drawn, mobile;
    try {
        drawn = layoutRender(page, { responsive: false, prefix: `wfl${++layoutRenderCount}-` });
        mobile = layoutRender(page, { responsive: true, prefix: 'wfl-', themed: Boolean(theme), standalone });
    } catch (error) { diagnostic(diagnostics, page, 'LAYOUT_LIMIT', error.message); }
    if (!drawn) return { diagnostics };
    const root = `.wfl-0{background:${bg};}`;
    // An honest state: say why the page has no captured layout.
    const note = page.attrs.note ? `<div style="margin:12px;padding:10px 14px;border:1px dashed #98a2b3;border-radius:8px;background:#f8fafc;color:#475467;font:13px/1.4 system-ui,sans-serif">${esc(String(page.attrs.note).slice(0, 160))}</div>` : '';
    drawn.html = note + drawn.html; mobile.html = note + mobile.html;
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${vw} ${ph}" width="${vw}" height="${ph}" role="img" aria-label="${esc(safeTitle)}"><title>${esc(safeTitle)}</title><foreignObject x="0" y="0" width="${vw}" height="${ph}"><div xmlns="http://www.w3.org/1999/xhtml" style="width:${vw}px;height:${ph}px;overflow:hidden;background:${bg}"><style>${drawn.css}</style>${drawn.html}</div></foreignObject></svg>`;
    const imagePolicy = standalone ? 'data:' : "'none'";
    const hasBridge = interactive && !standalone;
    const scriptPolicy = hasBridge ? `'${PREVIEW_ROUTE_HASH}'` : "'none'";
    const bridge = hasBridge ? `<script>${PREVIEW_ROUTE_BRIDGE}</script>` : '';
    const basePolicy = standalone ? "'none'" : 'about:';
    const base = standalone ? '' : '<base href="about:srcdoc">';
    const layoutCSS = mobile.css + root;
    const html = `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src ${scriptPolicy}; img-src ${imagePolicy};${theme ? ' font-src data:;' : ''} connect-src 'none'; form-action 'none'; base-uri ${basePolicy}">${base}<meta name="viewport" content="width=device-width, initial-scale=1"><title>${esc(safeTitle)}</title><style>*{box-sizing:border-box}html,body{margin:0;padding:0;background:${bg}}body{min-height:${ph}px}${baseCss}${theme ? themedLayoutColours(layoutCSS) : layoutCSS}${theme}</style></head><body${theme ? ' class="stencil-themed"' : ''}>${mobile.html}${bridge}</body></html>`;
    return { svg, html, diagnostics, explanation: explainWireframeDiagnostics(diagnostics) };
}

function designTokensCss(designTokens) {
    if (!designTokens || typeof designTokens !== 'object') return '';
    const c = designTokens.colors || {};
    const r = designTokens.rounded || {};
    const safeColor = v => (typeof v === 'string' && /^(?:#[0-9a-f]{3,8}|rgba?\([\d.,\s]+\))$/i.test(v.trim()) ? v.trim() : '');
    const safePx = v => (typeof v === 'string' && /^\d+(?:\.\d+)?px$/.test(v.trim()) ? v.trim() : '');
    const vars = [
        safeColor(c.primary) && `--wf-primary:${safeColor(c.primary)}`,
        safeColor(c.link) && `--wf-link:${safeColor(c.link)}`,
        safeColor(c.surface) && `--wf-surface:${safeColor(c.surface)}`,
        safeColor(c['surface-subtle']) && `--wf-surface-subtle:${safeColor(c['surface-subtle'])}`,
        safeColor(c.text) && `--wf-text:${safeColor(c.text)}`,
        safeColor(c['text-muted']) && `--wf-text-muted:${safeColor(c['text-muted'])}`,
        safePx(r.sm) && `--wf-radius-sm:${safePx(r.sm)}`,
        safePx(r.md) && `--wf-radius-md:${safePx(r.md)}`,
    ].filter(Boolean);
    return vars.length ? `:root{${vars.join(';')}}` : '';
}

export function renderWireframe(source, title = 'Wireframe', pageId, assets = [], { interactive = false, standalone = false, baseCss = '', stencilBase, designTokens } = {}) {
    const tokenCss = designTokensCss(designTokens);
    const mergedBaseCss = `${tokenCss}${baseCss}`;
    // Only the host supplies this manifest. DSL source can name an ID, never a URL.
    // Restrict even host-provided URLs to the exact project attachment endpoint.
    const assetURLs = Object.create(null);
    for (const asset of assets) {
        if (!/^image\/(?:png|jpeg|webp|svg\+xml)$/.test(asset.mime_type || '')) continue;
        if (standalone) {
            const prefix = `data:${asset.mime_type};base64,`;
            if (asset.url?.startsWith(prefix) && /^[A-Za-z0-9+/]+={0,2}$/.test(asset.url.slice(prefix.length))) assetURLs[String(asset.id)] = asset.url;
            continue;
        }
        try {
            const url = new URL(asset.url);
            if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) continue;
            if (!new RegExp(`^/api/workflows/studio/plan-workspaces/[1-9]\\d*/attachments/${Number(asset.id)}$`).test(url.pathname)) continue;
            assetURLs[String(asset.id)] = url.href;
        } catch { /* A missing or relative manifest URL remains a placeholder. */ }
    }
    const ast = parseWireframe(source), diagnostics = [...ast.diagnostics];
    const selected = pageId === undefined ? ast.screens[0] : ast.screens.find(screen => screen.attrs.id === pageId || screen.id === pageId || screen.label === pageId);
    const standaloneNoTemplate = String(selected?.attrs.uses || '').toLowerCase() === 'none';
    const theme = ['backend', 'ajax'].includes(selected?.attrs.layer) ? '' : stencilTheme(stencilBase);
    const page = (theme && !standaloneNoTemplate) ? withProjectShell(selected, stencilBase) : selected;
    if (!page && !diagnostics.some(d => d.severity === 'error')) diagnostic(diagnostics, null, 'UNKNOWN_PAGE', `Unknown page "${pageId}".`);
    if (page?.attrs.layout === 'v2' && !diagnostics.some(d => d.severity === 'error')) {
        const drawn = renderLayoutScreen(page, title, { standalone, interactive, baseCss: mergedBaseCss, theme });
        return { ...drawn, diagnostics: [...diagnostics, ...drawn.diagnostics], explanation: explainWireframeDiagnostics([...diagnostics, ...drawn.diagnostics]) };
    }
    let box;
    if (!diagnostics.some(d => d.severity === 'error')) {
        try { box = measure(page, numeric(page, 'width', { mobile: 390, tablet: 768, desktop: 920 }[page.attrs.device] || 920), diagnostics); }
        catch (error) { diagnostic(diagnostics, page, 'LAYOUT_LIMIT', error.message); }
    }
    const safeTitle = String(page?.label || title || 'Wireframe').slice(0, LIMIT.label);
    const width = (box?.width || 600) + 48;
    const offset = 24;
    const height = offset + (box?.height || 64) + 24;
    const invalid = box ? null : invalidPreviewCopy(diagnostics);
    const content = box ? renderSVG(box, 24, offset, assetURLs) : svgLines([invalid.title, ...wrap(invalid.tip, Math.max(280, width - 48), 13).slice(0, 4)], 24, offset + 20);
    const svgHeight = box ? height : Math.max(height, offset + 24 + 20 + (1 + Math.min(4, wrap(invalid.tip, Math.max(280, width - 48), 13).length)) * 20 + 24);
    const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${width} ${svgHeight}" width="${width}" height="${svgHeight}" role="img" aria-label="${esc(safeTitle)}"><title>${esc(safeTitle)}</title><rect width="100%" height="100%" fill="${palette.background}"/><g fill="${palette.ink}" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,sans-serif">${content}</g></svg>`;
    // Defense in depth, including if opened outside the caller's sandboxed iframe.
    // Only the interactive preview opts into the fixed, hash-pinned navigation script.
    // srcdoc otherwise inherits its embedder's URL: fragment links could reload
    // that network URL inside the frame. Pin resolution to an offline about URL.
    // At narrow preview widths use native document flow instead of clipping the
    // desktop coordinate canvas. The AST, labels and control bindings stay intact.
    const imagePolicy = standalone ? 'data:' : (Object.values(assetURLs).map(esc).join(' ') || "'none'");
    const hasBridge = interactive && !standalone;
    const scriptPolicy = hasBridge ? `'${PREVIEW_ROUTE_HASH}'` : "'none'";
    const bridge = hasBridge ? `<script>${PREVIEW_ROUTE_BRIDGE}</script>` : '';
    const basePolicy = standalone ? "'none'" : 'about:';
    const base = standalone ? '' : '<base href="about:srcdoc">';
    const htmlBody = box ? renderHTML(box, assetURLs, standalone) : `<div class="wf-invalid" role="alert"><strong>${esc(invalid.title)}</strong><p>${esc(invalid.tip)}</p><p class="wf-next">Next: fix the first error in the outline, or open Sitemap / All pages to browse the rest.</p></div>`;
    const html = `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src ${scriptPolicy}; img-src ${imagePolicy};${theme ? ' font-src data:;' : ''} connect-src 'none'; form-action 'none'; base-uri ${basePolicy}">${base}<meta name="viewport" content="width=device-width, initial-scale=1"><title>${esc(safeTitle)}</title><style>${css}${flowCSS}${mergedBaseCss}.wf-invalid{padding:20px;max-width:36rem;color:${palette.ink}}.wf-invalid strong{display:block;font-size:16px;margin-bottom:8px}.wf-invalid p{margin:0 0 8px;color:${palette.muted}}.wf-next{font-weight:500;color:${palette.accent}!important}${theme}</style></head><body${theme ? ' class="stencil-themed"' : ''}><div class="sheet" style="padding:24px;--page-width:${width}px"><div class="canvas" style="width:${box?.width || 552}px;height:${box?.height || 64}px">${htmlBody}</div></div>${bridge}</body></html>`;
    return { svg, html, diagnostics, explanation: explainWireframeDiagnostics(diagnostics) };
}
