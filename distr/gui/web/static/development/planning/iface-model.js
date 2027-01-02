// Interfaces canvas model (pure, no DOM; node-testable): turns the cached HTML sitemap plus the wire item's
// screens into canvas nodes in four bands (Backend, Frontend, Ajax, Guidance). A screen sets `layer=`.
// When it does not, the route decides. Edges come from real flow data, sidecar links, and wire `link` /
// `button` routes. A page with many outgoing links sits at the center of the whole map and the other
// pages sit on rings by hop. Otherwise each layer keeps its own band. A page comment is the sidecar
// note, or the first `#|` line under that screen. Nothing here invents links or writes content.
import { connectedSitemap, pageAccessGroup } from './sitemap.js?v=20261028-responsive';
import { hideJunkPages } from './page-filter.js?v=20261112-skip';
import { layoutSitemapTree } from './sitemap-tree-layout.js?v=20261213-affine-p2';

export const NODE = { w: 200, h: 168, guideH: 96, partH: 120, quietH: 56, gapX: 64, gapY: 56, laneGap: 88, laneHead: 34, linkGap: 48 };
export const OVERVIEW_NODE = { w: 176, h: 126, gapX: 36, gapY: 32, laneGap: 56, laneHead: 36 };
export const AUTH_ZONES = [
    { id: 'public', label: 'Public' },
    { id: 'workspace', label: 'Workspace' },
    { id: 'share', label: 'Client Share' },
    { id: 'admin', label: 'Admin' },
];
const AUTH_ZONE_IDS = new Set(AUTH_ZONES.map((z) => z.id));
export const LANES = [
    { id: 'public', label: 'Public (Outside)' },
    { id: 'auth', label: 'Authentication' },
    { id: 'app', label: 'App (Logged-in)' },
    { id: 'backend', label: 'Backend / Admin' },
    { id: 'ajax', label: 'Ajax / API' },
    { id: 'guidance', label: 'Guidance' },
];
const LAYERS = new Set(LANES.map((lane) => lane.id));
const AUTH_ROUTE = /(^|\/)(login|log-in|logout|signout|sign-out|register|signup|sign-up|activate|activation|resend-activation|forgot-password|reset-password|confirm-reset-password|validate-reset-link|validate-password|change-password|change-email|confirm-email|oauth|sso|auth|session)(\/|$)/i;
const APP_ROUTE = /^\/(account|profile|dashboard|orders|cart|checkout|wishlist|my-[^/]*|settings|billing|quotes|invoices|messages|notifications|members|portal|valuecard|workspace|charters|trips|clients|holds|passports|projects|boards|app)(\/|$)/i;
const SHARE_ROUTE = /^\/(share|preview|public-link|invite|guest|client-portal|client-share)(\/|$)|\/(share|preview|brochure|itinerary|proposal)\/:(token|share_token|uuid)\b|:(share_token|preview_token)\b/i;
const ADMIN_ROUTE = /^\/(admin|staff|ops|superuser|manage|backoffice)(\/|$)/i;

export function classifyAuthZone(node = {}, screen = null, access = '') {
    const explicit = String(node.authZone || node.auth_zone || screen?.attrs?.auth_zone || '').toLowerCase();
    if (AUTH_ZONE_IDS.has(explicit)) return explicit;
    const route = String(node.route || screen?.attrs?.route || '');
    const template = String(node.template || '').toLowerCase();
    const id = String(screen?.attrs?.id || node.screenKey || '');
    if (ADMIN_ROUTE.test(route) || template.startsWith('admin/') || /(^|-)admin($|-)/.test(id)) return 'admin';
    if (SHARE_ROUTE.test(route)) return 'share';
    if (access === 'signed-in' || node.auth === true || APP_ROUTE.test(route)) return 'workspace';
    return 'public';
}

export function nodeHealthState(node = {}, shot = null, quarantined = null) {
    if (quarantined?.quarantined) {
        const reason = String(quarantined.reason || '');
        if (/login|auth/i.test(reason)) {
            return { status: 'auth', label: 'Auth-gated', details: 'Quarantined capture (redirected to login; needs signed-in recapture)' };
        }
        return { status: 'error', label: 'Needs recapture', details: `Quarantined capture (${reason || 'identity mismatch'})` };
    }
    const health = shot?.health && typeof shot.health === 'object' ? shot.health : null;
    if (health) {
        const statusCode = Number(health.status_code || 200);
        const consoleCount = Number(health.console_errors?.count || 0);
        const failedReq = Number(health.failed_requests || 0);
        if (health.redirected_to_login || statusCode === 401 || statusCode === 403) {
            return { status: 'auth', label: 'Auth-gated', details: `Auth-gated (HTTP ${statusCode})` };
        }
        if (statusCode >= 400 || consoleCount > 0 || failedReq > 0) {
            const parts = [];
            if (statusCode >= 400) parts.push(`HTTP ${statusCode}`);
            if (consoleCount > 0) parts.push(`${consoleCount} console error${consoleCount === 1 ? '' : 's'}`);
            if (failedReq > 0) parts.push(`${failedReq} failed request${failedReq === 1 ? '' : 's'}`);
            return { status: 'error', label: 'Error', details: parts.join(', ') };
        }
        return {
            status: 'live',
            label: `Live ${statusCode}`,
            details: health.mobile_overflow ? `Live ${statusCode} (mobile overflow)` : `Live ${statusCode}`,
        };
    }
    if (shot?.notFound) return { status: 'error', label: 'Not found', details: 'Page returned 404' };
    if (shot?.image || shot?.full) return { status: 'live', label: 'Live', details: 'Captured screenshot available' };
    if (node.reality === 'planned' || node.status === 'missing') return { status: 'planned', label: 'Planned', details: 'Planned screen (not captured yet)' };
    return { status: 'planned', label: 'Code', details: 'In source code (not captured yet)' };
}

const API = /\.(xml|txt|json|csv|ics|pdf)$|^\/(api|media|static|assets|feeds?)(\/|$)|:path\b/i;
const EXIT = /(^|\/)(logout|signout|sign-out|redirect|send-again|go)(\/|$)/i;
const FORM = /(register|signup|sign-up|login|log-in|password|activate|activation|email|reset|confirm|validate|lookup|receiver|submit|upload|delete|search|contact|checkout|apply|subscribe)/i;

// page | rectangle (form / auth) | circle (API, media, static) | oval (redirect / exit / not-found)
export function defaultShape(node = {}, shot = null) {
    const route = String(node.route || '');
    if (API.test(route)) return 'circle';
    if (shot?.notFound || EXIT.test(route)) return 'oval';
    if (FORM.test(route) || FORM.test(String(node.view || ''))) return 'rectangle';
    return 'page';
}
export const SHAPE_KIND = { page: 'Page', rectangle: 'Form / account', circle: 'API, media or static file', oval: 'Redirect or exit', square: 'Square', diamond: 'Decision' };

const routeKey = (value) => {
    if (typeof value !== 'string' || !value.startsWith('/') || value.startsWith('//')) return '';
    const path = value.split(/[?#]/)[0];
    return path === '/' ? '/' : (path.replace(/\/+$/, '') || '/');
};

// Overview journey-map cards must not own "/" or bind to Home. A real page named
// "Overview" at /overview stays a page; "Overview · …" or route / is guidance.
export function isJourneyMap(label, route = '', layer = '') {
    if (!/^overview\b/i.test(String(label || ''))) return false;
    const r = String(route || '');
    const ly = String(layer || '').toLowerCase();
    if (ly === 'guidance' || r === '' || r === '/') return true;
    return /[·]|journey\s*map/i.test(String(label || ''));
}

export function isFlowMap(label, route = '', layer = '') {
    const text = String(label || '').trim();
    if (!/^flow\s*map\b/i.test(text)) return false;
    const r = String(route || '').trim();
    const ly = String(layer || '').toLowerCase();
    return ly === 'guidance' || r === '' || /[·]/.test(text);
}

export function isBaseTemplate(label, route = '', layer = '') {
    const text = String(label || '').trim();
    if (!/^base\s*template\b/i.test(text)) return false;
    const r = String(route || '').trim();
    const ly = String(layer || '').toLowerCase();
    return ly === 'guidance' || r === '' || /[·]/.test(text);
}

export function mergeRouteAliases(nodes, edges) {
    const mergedAliases = [];
    const byNormRoute = new Map();
    const remap = new Map();
    const kept = [];
    for (const node of nodes) {
        const rawRoute = String(node.route || '').trim();
        if (!rawRoute || node.lane === 'guidance') {
            kept.push(node);
            continue;
        }
        const norm = normalizePageRoute(rawRoute);
        const existing = byNormRoute.get(norm);
        if (!existing) {
            byNormRoute.set(norm, node);
            kept.push(node);
            continue;
        }
        // Keep the richer/canonical node (prefer one with sitemapId, then shot, then earlier order).
        const keepNew = (!existing.sitemapId && Boolean(node.sitemapId)) || (!existing.shot?.image && Boolean(node.shot?.image) && Boolean(existing.sitemapId) === Boolean(node.sitemapId));
        const canonical = keepNew ? node : existing;
        const alias = keepNew ? existing : node;
        if (keepNew) {
            const idx = kept.indexOf(existing);
            if (idx >= 0) kept[idx] = canonical;
            byNormRoute.set(norm, canonical);
        }
        remap.set(alias.key, canonical.key);
        canonical.aliases = [...(canonical.aliases || []), { key: alias.key, screenKey: alias.screenKey || '', label: alias.label, route: alias.route }];
        if (alias.note && !String(canonical.note || '').includes(alias.note)) {
            canonical.note = canonical.note ? `${canonical.note}\n${alias.note}` : alias.note;
        }
        if (alias.links && Object.keys(alias.links).length) {
            canonical.links = { ...alias.links, ...(canonical.links || {}) };
        }
        mergedAliases.push({ canonical: canonical.label, alias: alias.label, route: norm, reason: 'same canonical route' });
    }
    const remappedEdges = [];
    const seen = new Set();
    for (const e of edges) {
        const from = remap.get(e.from) || e.from;
        const to = remap.get(e.to) || e.to;
        if (!from || !to || from === to) continue;
        const sig = `${from}>${to}:${e.kind || 'link'}`;
        if (seen.has(sig)) continue;
        seen.add(sig);
        remappedEdges.push(from === e.from && to === e.to ? e : { ...e, from, to });
    }
    return { nodes: kept, edges: remappedEdges, mergedAliases };
}

function screenSlug(label, route, taken) {
    const raw = String(label || route || 'page').normalize('NFKD').replace(/[^\w\s-]/g, ' ').trim().toLowerCase().replace(/[\s_]+/g, '-').replace(/-+/g, '-').replace(/^[^a-z]+/, '') || 'page';
    const base = raw.slice(0, 56);
    let id = base, n = 2;
    while (taken.has(id)) id = `${base}-${n++}`;
    taken.add(id);
    return id;
}

function routePrefix(route) {
    const part = String(route || '').split('/').filter(Boolean)[0];
    if (!part || part.startsWith(':') || part === '*') return '';
    return `/${part}`;
};

export function normalizePageRoute(route) {
    const path = String(route || '').split(/[?#]/)[0].replace(/\/+$/, '') || '/';
    return path.startsWith('/') ? path : `/${path}`;
}

// Saved shots are keyed by sitemap id, wire screen key, or the page's route.
// Pencil draft thumbnails are keyed by the saved page's screen id, never by a live capture.
export function pencilThumbFor(captures, node = {}, screenKey = '', screenId = '') {
    const pencil = captures?.pencil;
    if (!pencil) return null;
    for (const key of [screenId, screenKey, node.screenKey, node.sitemapId, node.id]) {
        if (key && pencil[key]?.src) return pencil[key];
    }
    const route = normalizePageRoute(node.route || node.declared_route || '');
    return route && pencil[route]?.src ? pencil[route] : null;
}

export function captureFor(captures, node = {}, screenKey = '') {
    if (!captures) return null;
    const pages = captures.pages || {};
    const byRoute = captures.byRoute || {};
    const route = normalizePageRoute(node.route || node.declared_route || '');
    // A list is not a detail preview. Match dynamic samples by stable screen
    // identity and the entire path, without falling back to a parent route.
    const keys = [node.sitemapId, screenKey, node.screenKey, node.id];
    const matches = (shot) => {
        if (!shot || shot.quarantined || shot.identity?.valid === false) return false;
        if (!shot.route || !(node.route || node.declared_route)) return true;
        const actual = normalizePageRoute(shot.route);
        if (route === actual) return true;
        const parts = route.split('/'), values = actual.split('/');
        if (parts.at(-1) === '*') parts.pop();
        else if (parts.length !== values.length) return false;
        return parts.every((part, i) => part.startsWith(':') ? Boolean(values[i]) : part === values[i]);
    };
    const candidates = [...keys.filter(Boolean).map(key => pages[key]), byRoute[route]].filter(matches);
    return candidates.find(shot => shot.image) || candidates[0] || null;
}

const AJAX = /\/(ajax|api)(\/|$)|xhr|\.json$/i;
const DOWNLOAD = /\/(download|export|import|publish)(\/|$)/i;
const LOOKUP = /\/(perk-card|per-card|profile)\/(lookup|receiver)$/i;
const TRANSLATE = /^\/(files|translate|publish|export|import)(\/|$)/i;

// JSON, file, POST-only, media, robots, and scan-marked AJAX routes are compact URL cards, not pages.
export function isEndpoint(node = {}, screen = null) {
    const explicit = String(screen?.attrs?.layer || node.layer || node.lane || '').toLowerCase();
    if (explicit === 'ajax') return true;
    const route = String(node.route || screen?.attrs?.route || '');
    const path = route.split(/[?#]/)[0].replace(/\/+$/, '') || (route ? '/' : '');
    if (AJAX.test(path) || API.test(path) || DOWNLOAD.test(path) || LOOKUP.test(path) || TRANSLATE.test(path)) return true;
    const methods = node.methods || screen?.attrs?.methods;
    const listed = Array.isArray(methods) ? methods.map((m) => String(m).toUpperCase()) : [];
    const single = String(screen?.attrs?.method || node.method || '').toUpperCase();
    const verbs = listed.length ? listed : (single ? [single] : []);
    if (verbs.length && verbs.every((m) => m !== 'GET' && m !== 'HEAD')) return true;
    const view = String(node.view || screen?.attrs?.view || '');
    const kind = String(node.scanKind || screen?.attrs?.kind || '').toLowerCase();
    if (kind === 'api' || kind === 'endpoint' || kind === 'ajax') return true;
    if (/JsonResponse|APIView|ViewSet|FileResponse|StreamingResponse/i.test(view) && !/Template|render/i.test(view)) return true;
    return false;
}

// First `#|` line under each screen, keyed by screen id. The wire parser skips those lines.
export function screenComments(source) {
    const out = new Map();
    let id = '';
    let open = false;
    for (const line of String(source || '').split('\n')) {
        const screen = /^\s*screen\b(.*)$/.exec(line);
        if (screen) {
            id = (/\bid=([A-Za-z][\w-]*)/.exec(screen[1]) || [])[1] || '';
            open = true;
            continue;
        }
        if (!open) continue;
        const desc = /^\s*#\| ?(.*)$/.exec(line);
        if (desc) {
            const text = desc[1].trim();
            if (id && text && !out.has(id)) out.set(id, text);
            continue;
        }
        if (line.trim()) open = false;
    }
    return out;
}

export function pageLayer(node = {}, screen = null, access = '') {
    const explicit = String(screen?.attrs?.layer || node.layer || '').toLowerCase();
    if (LAYERS.has(explicit)) return explicit;
    if (node.shape === 'diamond') return 'guidance';
    const route = String(node.route || '');
    const template = String(node.template || '');
    const id = String(screen?.attrs?.id || node.screenKey || '');
    if (isEndpoint(node, screen) || AJAX.test(route) || API.test(route)) return 'ajax';
    if (route.startsWith('/admin') || template.startsWith('admin/') || /(^|-)admin($|-)/.test(id)) return 'backend';
    if (AUTH_ROUTE.test(route) || /(^|-)(login|logout|register|signup|password|auth)($|-)/.test(id)) return 'auth';
    if (access === 'signed-in' || node.auth === true || APP_ROUTE.test(route)) return 'app';
    return 'public';
}

// sitemap: workspace.sitemap (may be null), screens: parseWireframe(...).screens, captures: pageCaptureFor(...)
// meta: readSidecar(content, 'wire').nodes keyed by screen attrs.id.
export function journeyRelationships(nodes, graph, reviews = {}) {
    const keys = new Map(nodes.filter(n => n.route).map(n => [normalizePageRoute(n.route), n.key]));
    return graph.matrix.flatMap(row => {
        const from = keys.get(row.origin), to = keys.get(row.destination);
        if (!from || !to) return [];
        const detail = row.menu ? graph.menus[row.menu] : row;
        const verified = row.result === 'verified' && row.observed === row.destination &&
            Boolean(row.evidence) && !['inferred', 'parent'].includes(row.kind);
        return [{ ...row, from, to, label: detail.action, chrome: row.kind === 'menu',
            journey: verified, verified, review: reviews[row.id] || null }];
    });
}

export function buildIfaceModel({ journeys = null, reviews = {}, sitemap = null, screens = [], captures = null, meta = {}, source = '', includeOrphans = false } = {}) {
    const graph = connectedSitemap(sitemap || {}, screens);
    const byScreen = new Map(screens.map((s) => [String(s.id), s]));
    const comments = screenComments(source);
    const used = new Set();
    const nodes = [];
    const takenKeys = new Set();
    for (const screen of screens) if (screen?.attrs?.id) takenKeys.add(screen.attrs.id);
    const textPos = new Map(screens.map((s, i) => [s, i]));
    const add = (base, screen) => {
        const journey = isJourneyMap(base.label || screen?.label, base.route, screen?.attrs?.layer);
        if (journey) base.route = '';
        const screenKey = screen?.attrs?.id || (screen ? screenSlug(base.label, base.route, takenKeys) : '');
        const shot = captureFor(captures, base, screenKey);
        const sidecar = screenKey ? (meta[screenKey] || null) : null;
        const shape = sidecar?.shape || defaultShape(base, shot);
        const note = sidecar?.note || comments.get(screenKey) || '';
        const rawMethod = String(screen?.attrs?.method || '').toUpperCase();
        const method = /^(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)$/.test(rawMethod) ? rawMethod : '';
        const access = screen?.attrs?.project_shell === 'signed-in-customer' || (base.route === '/shop/orders' && captures?.quarantined?.[screenKey]?.reason?.includes('login'))
            ? 'signed-in' : pageAccessGroup({ ...base, id: base.sitemapId || screenKey }, shot);
        const lane = journey ? 'guidance' : pageLayer({ ...base, shape, screenKey }, screen, access);
        const authZone = classifyAuthZone({ ...base, screenKey }, screen, access);
        const kind = journey ? 'guidance' : (isEndpoint({ ...base, shape, screenKey, method, lane }, screen) || lane === 'ajax' || EXIT.test(String(base.route || '')) ? 'endpoint' : 'page');
        const summary = [];
        const stencilBlocks = [];
        const BLOCK_TYPES = new Set(['header', 'nav', 'hero', 'heading', 'form', 'input', 'textarea', 'select', 'button', 'card', 'section', 'list', 'table', 'image', 'footer']);
        const collect = node => {
            const label = node.label || node.attrs?.label || '';
            if (['button', 'link', 'input', 'section', 'form'].includes(node.type) && label && !summary.includes(label)) summary.push(label);
            if (BLOCK_TYPES.has(node.type) && stencilBlocks.length < 10) {
                stencilBlocks.push({ type: node.type, label: String(label).slice(0, 32) });
            }
            for (const child of node.children || []) if (summary.length < 12 || stencilBlocks.length < 10) collect(child);
        };
        if (screen) collect(screen);
        const quarantinedMap = captures?.quarantined || {};
        const quarantined = quarantinedMap[base.sitemapId] || quarantinedMap[screenKey] || quarantinedMap[base.screenKey] || quarantinedMap[base.id] || (base.route ? quarantinedMap[normalizePageRoute(base.route)] : null) || null;
        const status = ((base.status === 'missing' || base.status === 'incomplete') && (shot || screen)) ? 'wired' : base.status;
        const reality = base.reality || (shot?.image ? 'live' : (base.view || base.template ? 'code' : 'planned'));
        const health = nodeHealthState({ ...base, reality, status }, shot, quarantined);
        nodes.push({ ...base, outline: base.route && captures?.outlines
            ? (captures.outlines[normalizePageRoute(base.route)] || { status: 'missing' }) : null,
            pencil: pencilThumbFor(captures, base, screenKey, screen ? String(screen.id) : ''),
            key: base.key, screenId: screen ? String(screen.id) : '', screenKey, shot, access, authZone, reality, health,
            sourceFile: base.sourceFile || '', sourceLine: base.sourceLine ?? null, sampleRoute: base.sampleRoute || '', actions: base.actions || [],
            status, summary, stencilBlocks,
            shape, shapeSource: sidecar?.shape ? 'sidecar' : 'default', note, method, links: sidecar?.links || {},
            // Storyboard shots: position in the board text and the board's manual order (null = none).
            textIndex: screen ? textPos.get(screen) : 100000 + nodes.length,
            manualOrder: Number.isInteger(sidecar?.order) ? sidecar.order : null,
            // Storyboard shots fed by a generative board node ("<board id>:<node id>"); the card shows that node's output.
            source: typeof sidecar?.source === 'string' ? sidecar.source : '',
            startFrame: sidecar?.start_frame || '',
            lane, kind, quiet: Boolean(shot?.notFound) && !screen });
    };
    for (const n of graph.nodes) {
        const screen = n.screenId ? byScreen.get(n.screenId) : null;
        if (screen) used.add(String(screen.id));
        add({ key: `s:${n.id}`, sitemapId: n.id, label: n.label, route: n.route, template: n.template, view: n.view, status: n.status, auth: n.auth, section: n.section || '',
            authZone: n.authZone, reality: n.reality, sourceFile: n.sourceFile, sourceLine: n.sourceLine, sampleRoute: n.sampleRoute, actions: n.actions }, screen);
    }
    for (const screen of screens) {
        if (used.has(String(screen.id))) continue;
        const route = routeKey(screen.attrs?.route) || '';
        const base = { key: `w:${screen.id}`, sitemapId: '', label: String(screen.label || screen.attrs?.id || 'Page').slice(0, 80), route, template: screen.attrs?.uses || '', view: '', status: '', auth: false };
        add(base, screen);
    }
    const hidden = hideJunkPages(nodes);
    for (let i = nodes.length - 1; i >= 0; i -= 1) {
        const node = nodes[i];
        const reason = isJourneyMap(node.label, node.route, node.lane)
            ? 'journey map'
            : isFlowMap(node.label, node.route, node.lane)
            ? 'flow map'
            : isBaseTemplate(node.label, node.route, node.lane)
            ? 'base template'
            : '';
        if (!reason) continue;
        hidden.unshift({ label: node.label, route: node.route, reason });
        nodes.splice(i, 1);
    }
    const byKey = new Map(nodes.map((n) => [n.key, n]));
    const bySitemap = new Map(nodes.filter((n) => n.sitemapId).map((n) => [n.sitemapId, n]));
    const byScreenKey = new Map(nodes.filter((n) => n.screenKey).map((n) => [n.screenKey, n]));
    const edges = [];
    const seenEdges = new Map();
    // Hierarchy parents are structural only; typed flow edges always outrank them.
    const FLOW_RANK = { parent: 0, navigation: 1, link: 1, journey: 2, redirect: 3, auth: 4, success: 5, failure: 6, form: 7 };
    const addEdge = (from, to, kind, label, journey = false) => {
        if (!from || !to || from === to) return;
        const key = `${from}>${to}`;
        const existing = seenEdges.get(key);
        if (existing) {
            if (existing.kind === 'parent' && kind !== 'parent') {
                // Keep the hierarchy link for tree layout while the typed flow edge drives rendering.
                Object.assign(existing, { kind, label: label || existing.label, journey, hierarchyParent: true });
                return;
            }
            if (existing.kind !== 'parent' && kind === 'parent') {
                existing.hierarchyParent = true;
                return;
            }
            const priorRank = FLOW_RANK[existing.kind] ?? 1, nextRank = FLOW_RANK[kind] ?? 1;
            if (nextRank > priorRank || (journey && !existing.journey && nextRank === priorRank)) Object.assign(existing, { kind, label, journey });
            return;
        }
        const edge = { from, to, kind, label: label || '', journey };
        seenEdges.set(key, edge);
        edges.push(edge);
    };
    for (const e of graph.edges) {
const a = bySitemap.get(e.from), b = bySitemap.get(e.to);
        if (a && b) addEdge(a.key, b.key, e.kind, e.label || '');
    }
    for (const n of nodes) for (const [target, label] of Object.entries(n.links || {})) {
        const b = byScreenKey.get(target);
        if (b) addEdge(n.key, b.key, 'link', String(label || ''), true);
    }
    const byRoute = new Map();
    for (const n of nodes) {
        if (!n.route || n.lane === 'guidance' || isJourneyMap(n.label, n.route, n.lane)) continue;
        if (!byRoute.has(n.route)) byRoute.set(n.route, n);
    }
    const walkLinks = (screenNode, found, inNavigation = false) => {
        if (!screenNode || typeof screenNode !== 'object') return;
        const route = routeKey(screenNode.attrs?.route || screenNode.attrs?.href || '');
        const shared = inNavigation || ['nav', 'header', 'footer', 'menu'].includes(screenNode.type);
        if ((screenNode.type === 'link' || screenNode.type === 'button') && route) {
            const target = byRoute.get(route);
            const label = String(screenNode.label || '');
            const journey = !shared && (screenNode.type === 'button' || (label && label.toLowerCase() !== target?.label.toLowerCase()));
            found.push({ target, label, journey: Boolean(journey) });
        }
        for (const child of screenNode.children || []) walkLinks(child, found, shared);
    };
    for (const screen of screens) {
        const from = nodes.find((n) => n.screenId === String(screen.id));
        if (!from) continue;
        const found = [];
        walkLinks(screen, found);
        for (const link of found) addEdge(from.key, link.target?.key, 'link', link.label, link.journey);
    }
    // Hierarchy parent edges arrive from the scan's navigation and journey analysis.
    // No URL-prefix parents are invented here.
    markChromeEdges(nodes, edges);
    const states = pageStates(source, meta);
    for (const node of nodes) node.state = states.get(node.screenKey) || states.get(node.key) || 'normal';
    // Quarantine stale / deleted screens out of the primary canvas grid into model.orphans.
    const orphans = (graph.orphans || []).map((o) => ({
        key: `orphan:${o.id || o.route || o.label}`,
        screenKey: o.id || '',
        label: String(o.label || o.route || 'Orphan'),
        route: String(o.route || ''),
        reality: 'stale',
        reason: 'unreachable in scan',
    }));
    const activeNodes = [];
    const quarantinedKeys = new Set();
    for (const node of nodes) {
        const isStale = !includeOrphans && (node.state === 'deleted' || STALE_LABEL.test(node.label || '') || node.reality === 'stale');
        if (isStale) {
            quarantinedKeys.add(node.key);
            orphans.push({
                key: node.key,
                screenId: node.screenId,
                screenKey: node.screenKey,
                label: node.label,
                route: node.route,
                reality: 'stale',
                reason: node.state === 'deleted' || STALE_LABEL.test(node.label || '') ? 'stale (removed from code)' : 'orphan',
            });
        } else {
            activeNodes.push(node);
        }
    }
    const preAliasEdges = quarantinedKeys.size
        ? edges.filter((e) => !quarantinedKeys.has(e.from) && !quarantinedKeys.has(e.to))
        : edges;
    const aliased = mergeRouteAliases(activeNodes, preAliasEdges);
    const finalNodes = aliased.nodes;
    const finalEdges = aliased.edges;
    const activeByKey = new Map(finalNodes.map((n) => [n.key, n]));
    const relationships = journeys ? journeyRelationships(finalNodes, journeys, reviews) : [];
    const hiddenByReason = {};
    for (const h of hidden) hiddenByReason[h.reason] = (hiddenByReason[h.reason] || 0) + 1;
    const pageCount = countSitemapPages(finalNodes);
    const endpointCount = finalNodes.filter((n) => n.kind === 'endpoint').length;
    const guidanceCount = finalNodes.filter((n) => n.lane === 'guidance' && n.kind !== 'endpoint').length;
    const inventory = {
        rawScreens: screens.length,
        canvasObjects: finalNodes.length,
        pageCount,
        endpointCount,
        guidanceCount,
        orphanCount: orphans.length,
        hiddenCount: hidden.length,
        hiddenByReason,
        mergedAliases: aliased.mergedAliases,
    };
    // Outlined counts real pages only (guidance and endpoints are not pages).
    return { nodes: finalNodes, relationships, edges: journeys
        ? [...finalEdges.map(e => ({ ...e, kind: e.kind === 'parent' ? 'parent' : 'inferred', verified: false, journey: false })),
           ...relationships.filter(e => e.verified && e.from !== e.to)] : finalEdges, byKey: activeByKey, orphans, coverage: graph.coverage, note: graph.note, hidden,
        inventory,
        outlined: finalNodes.filter((n) => n.screenId && n.lane !== 'guidance' && n.kind !== 'endpoint').length };
}

export function focusIfaceJourney(model, anchor) {
    if (!anchor || !model.byKey.has(anchor)) return model;
    const links = model.edges.filter(edge => !edge.chrome && edge.kind !== 'parent');
    const incoming = links.filter(edge => edge.to === anchor).map(edge => edge.from);
    const outgoing = links.filter(edge => edge.from === anchor).map(edge => edge.to);
    const keys = new Set([...incoming, anchor, ...outgoing]);
    const nodes = [...keys].map(key => ({ ...model.byKey.get(key) }));
    return { ...model, nodes, byKey: new Map(nodes.map(node => [node.key, node])),
        edges: links.filter(edge => keys.has(edge.from) && keys.has(edge.to)) };
}

const GENERATED = /^\s*#\s*@generated\s+scan:\S+\s+hash:([0-9a-f]{8})\s*$/;
const STALE_MARK = /^\s*#\s*@stale\s+scan:\S+\s+/;
const STALE_LABEL = /\s*\(stale\)\s*$/i;

// Derive normal / changed / deleted from generated-hash and stale markers, or a sidecar state.
export function pageStates(source = '', meta = {}) {
    const states = new Map();
    const lines = String(source || '').split('\n');
    let marker = '';
    let stale = false;
    let hasMarkers = false;
    const screens = [];
    for (const line of lines) {
        if (GENERATED.test(line)) { marker = 'generated'; hasMarkers = true; stale = false; continue; }
        if (STALE_MARK.test(line)) { marker = 'stale'; hasMarkers = true; stale = true; continue; }
        const screen = /^\s*screen\b(.*)$/.exec(line);
        if (screen) {
            const id = (/\bid=([A-Za-z][\w-]*)/.exec(screen[1]) || [])[1] || '';
            const label = (/"([^"]*)"/.exec(screen[1]) || [])[1] || '';
            screens.push({ id, label, marker, stale: stale || STALE_LABEL.test(label) });
            marker = '';
            stale = false;
        }
    }
    for (const screen of screens) {
        if (!screen.id) continue;
        const sidecar = meta[screen.id]?.state;
        if (sidecar === 'deleted' || sidecar === 'changed' || sidecar === 'normal') states.set(screen.id, sidecar);
        else if (screen.stale) states.set(screen.id, 'deleted');
        else if (screen.marker === 'generated') states.set(screen.id, 'normal');
        else if (hasMarkers) states.set(screen.id, 'changed');
        else states.set(screen.id, 'normal');
    }
    return states;
}

function markChromeEdges(nodes, edges) {
    const pages = nodes.filter((node) => node.lane !== 'guidance').length || nodes.length;
    // On a large map a page a tenth of the site links to (login, home) is shared navigation, not a flow.
    const threshold = nodes.length > MAX_RADIAL_PAGES
        ? Math.max(4, Math.ceil(pages * LARGE_CHROME_SHARE))
        : Math.max(3, Math.ceil(pages * 0.4));
    const incoming = new Map();
    const outgoing = new Map();
    for (const edge of edges) {
        incoming.set(edge.to, (incoming.get(edge.to) || 0) + 1);
        outgoing.set(edge.from, (outgoing.get(edge.from) || 0) + 1);
    }
    const byKey = new Map(nodes.map((node) => [node.key, node]));
    for (const edge of edges) {
        const from = byKey.get(edge.from);
        const manyIn = (incoming.get(edge.to) || 0) >= threshold;
        const overviewOut = from && (isJourneyMap(from.label, from.route, from.lane) || (/^overview\b/i.test(from.label || '') && (outgoing.get(edge.from) || 0) >= threshold));
        edge.chrome = !edge.journey && Boolean(manyIn || overviewOut);
    }
}

const HUB_LINKS = 3;
const MAX_RADIAL_PAGES = 40;
const LARGE_CHROME_SHARE = 0.1;
const UNTANGLE_PASSES = 6;

// Large maps: swap same-size cards inside a lane while that shortens their visible links.
// Deterministic (fixed scan order), and only positions change; no card is added or dropped.
function untangle(nodes, edges) {
    const byKey = new Map(nodes.map((node) => [node.key, node]));
    const near = new Map(nodes.map((node) => [node.key, []]));
    for (const edge of edges) {
        if (edge.chrome || edge.from === edge.to) continue;
        const a = byKey.get(edge.from), b = byKey.get(edge.to);
        if (!a || !b) continue;
        near.get(a.key).push(b);
        near.get(b.key).push(a);
    }
    const cost = (node, x, y) => near.get(node.key).reduce((sum, other) => sum + Math.hypot(x - other.x, y - other.y), 0);
    const linked = nodes.filter((node) => near.get(node.key).length);
    for (let pass = 0; pass < UNTANGLE_PASSES; pass += 1) {
        let moved = false;
        for (const a of linked) {
            for (const b of nodes) {
                if (a === b || a.lane !== b.lane || a.h !== b.h) continue;
                const before = cost(a, a.x, a.y) + cost(b, b.x, b.y);
                const after = cost(a, b.x, b.y) + cost(b, a.x, a.y);
                if (after < before - 1) {
                    [a.x, b.x] = [b.x, a.x];
                    [a.y, b.y] = [b.y, a.y];
                    moved = true;
                }
            }
        }
        if (!moved) break;
    }
}

function cardHeight(node) {
    if (node.lane === 'guidance') return NODE.guideH;
    if (node.kind === 'endpoint' || node.lane === 'ajax') return NODE.quietH;
    return node.quiet ? NODE.quietH : NODE.h;
}

// Undirected hop from the hub. A direct link is ring 1. The page after that is ring 2.
function hopRings(nodes, edges, hubKey) {
    const ids = new Set(nodes.map((node) => node.key));
    const next = new Map();
    const link = (from, to) => {
        if (!ids.has(from) || !ids.has(to) || from === to) return;
        const list = next.get(from) || [];
        if (!list.includes(to)) list.push(to);
        next.set(from, list);
    };
    for (const edge of edges) { link(edge.from, edge.to); link(edge.to, edge.from); }
    const dist = new Map([[hubKey, 0]]);
    const queue = [hubKey];
    while (queue.length) {
        const cur = queue.shift();
        const hop = dist.get(cur);
        for (const key of next.get(cur) || []) {
            if (dist.has(key)) continue;
            dist.set(key, hop + 1);
            queue.push(key);
        }
    }
    return dist;
}

function hubNode(nodes, edges) {
    const ids = new Set(nodes.map((node) => node.key));
    const out = new Map();
    for (const edge of edges) {
        if (!ids.has(edge.from) || !ids.has(edge.to) || edge.from === edge.to) continue;
        const list = out.get(edge.from) || [];
        if (!list.includes(edge.to)) list.push(edge.to);
        out.set(edge.from, list);
    }
    let hub = null, best = 0;
    const ordered = [...nodes].sort((a, b) => a.label.localeCompare(b.label) || a.route.localeCompare(b.route));
    for (const node of ordered) {
        const count = (out.get(node.key) || []).length;
        if (count > best) { best = count; hub = node; }
    }
    return best >= HUB_LINKS ? hub : null;
}

// ponytail: even rings, not a force layout. Cards on one ring share a radius. Upgrade path is an
// overlap pass if a ring mixes very different card heights and a chord still clips.
function layoutRadial(model, hub) {
    const dist = hopRings(model.nodes, model.edges || [], hub.key);
    const byHop = new Map();
    const loose = [];
    for (const node of model.nodes) {
        if (node.key === hub.key) continue;
        const hop = dist.get(node.key);
        if (hop == null) loose.push(node);
        else {
            const list = byHop.get(hop) || [];
            list.push(node);
            byHop.set(hop, list);
        }
    }
    const gap = NODE.gapX + NODE.linkGap;
    const chord = NODE.w + gap;
    const spots = [{ node: hub, cx: 0, cy: 0 }];
    let prev = 0;
    const ringRadius = (count, minRadius) => Math.max(minRadius, count < 2 ? chord : (count * chord) / (2 * Math.PI));
    const placeArc = (nodes, radius) => {
        const groups = LANES.map((lane) => nodes.filter((node) => node.lane === lane.id)).filter((group) => group.length);
        const count = nodes.length;
        const gapAngle = groups.length > 1 ? Math.min(0.5, Math.PI / Math.max(count, 1)) : 0;
        const step = count ? (2 * Math.PI - gapAngle * (groups.length - 1)) / count : 0;
        let angle = -Math.PI / 2;
        for (const group of groups) {
            for (const node of group) {
                spots.push({ node, cx: Math.cos(angle) * radius, cy: Math.sin(angle) * radius });
                angle += step;
            }
            angle += gapAngle;
        }
    };
    for (const hop of [...byHop.keys()].sort((a, b) => a - b)) {
        const ring = byHop.get(hop).slice().sort((a, b) => (
            LANES.findIndex((lane) => lane.id === a.lane) - LANES.findIndex((lane) => lane.id === b.lane)
            || a.label.localeCompare(b.label) || a.route.localeCompare(b.route)
        ));
        for (let index = 0; index < ring.length; index += 8) {
            const slice = ring.slice(index, index + 8);
            const radius = ringRadius(slice.length, prev + NODE.h + gap);
            placeArc(slice, radius);
            prev = radius;
        }
    }
    if (loose.length) {
        loose.sort((a, b) => a.label.localeCompare(b.label) || a.route.localeCompare(b.route));
        const count = loose.length;
        const fit = count < 2 ? NODE.w + NODE.gapX : (count * (NODE.w + NODE.gapX)) / (2 * Math.PI);
        const radius = Math.max(prev + NODE.h + gap, fit);
        loose.forEach((node, index) => {
            const angle = (2 * Math.PI * index) / count;
            spots.push({ node, cx: Math.cos(angle) * radius, cy: Math.sin(angle) * radius });
        });
    }
    let minX = Infinity, minY = Infinity;
    for (const spot of spots) {
        minX = Math.min(minX, spot.cx - NODE.w / 2);
        minY = Math.min(minY, spot.cy - cardHeight(spot.node) / 2);
    }
    let width = NODE.w, height = 0;
    for (const spot of spots) {
        const h = cardHeight(spot.node);
        spot.node.x = Math.round(spot.cx - NODE.w / 2 - minX);
        spot.node.y = Math.round(spot.cy - h / 2 - minY);
        spot.node.w = NODE.w;
        spot.node.h = h;
        width = Math.max(width, spot.node.x + NODE.w);
        height = Math.max(height, spot.node.y + h);
    }
    return { lanes: [], width, height: Math.max(height, NODE.h), cols: 0, focus: 'hub' };
}

// One outgoing edge per page, kept inside the lane. A chain of two or more is placed as its own row.
function flowChains(rows, edges) {
    const ids = new Set(rows.map((n) => n.key));
    const byKey = new Map(rows.map((n) => [n.key, n]));
    const next = new Map();
    const incoming = new Set();
    for (const edge of edges) {
        if (!ids.has(edge.from) || !ids.has(edge.to) || next.has(edge.from)) continue;
        next.set(edge.from, edge.to);
        incoming.add(edge.to);
    }
    const seen = new Set();
    const chains = [];
    for (const node of rows) {
        if (seen.has(node.key) || incoming.has(node.key)) continue;
        const chain = [];
        let cur = node;
        while (cur && !seen.has(cur.key)) {
            seen.add(cur.key);
            chain.push(cur);
            cur = byKey.get(next.get(cur.key));
        }
        if (chain.length > 1) chains.push(chain);
        else for (const step of chain) seen.delete(step.key);
    }
    return { chains, rest: rows.filter((n) => !seen.has(n.key)) };
}

// Storyboard frame sequence. A board's saved manual order (drag-to-reorder) wins; frames without one (newly
// added) follow in the order they appear in the board text. With no manual order at all the sequence is just the
// board text order, so the text and the strip can never disagree. Never alphabetical.
export function storyboardOrder(nodes) {
    const byText = (a, b) => (a.textIndex ?? 0) - (b.textIndex ?? 0);
    const manual = nodes.filter((n) => Number.isInteger(n.manualOrder)).sort((a, b) => a.manualOrder - b.manualOrder || byText(a, b));
    const rest = nodes.filter((n) => !Number.isInteger(n.manualOrder)).sort(byText);
    return [...manual, ...rest];
}

// Storyboard boards: every frame in one left-to-right row (a film strip). Pinned positions are ignored here
// (the pins file is shared by every board in the workspace); the strip order is the frame order.
function layoutStrip(model) {
    const step = NODE.w + NODE.gapX;
    const ordered = storyboardOrder(model.nodes);
    let height = NODE.h;
    ordered.forEach((node, i) => {
        node.x = i * step;
        node.y = NODE.laneHead;
        node.w = NODE.w;
        node.h = cardHeight(node);
        node.pinned = false;
        height = Math.max(height, node.h);
    });
    const width = Math.max(NODE.w, ordered.length * step - NODE.gapX);
    const lanes = ordered.length ? [{ id: 'public', label: 'Storyboard Shots', count: ordered.length, x: -14, y: 0, w: width + 28, h: NODE.laneHead + height + 10 }] : [];
    return { lanes, width, height: NODE.laneHead + height + 10, cols: ordered.length, large: false, strip: true, focus: 'strip' };
}

// 30,000 ft Overview layout: groups pages by Auth Zone (Public, Workspace, Client Share, Admin)
// and Journey Swimlanes derived from real navigation links and route hierarchy.
function layoutOverview(model, { aspect = 1.6 } = {}) {
    const lanes = [];
    let y = 0;
    let width = OVERVIEW_NODE.w;
    const total = model.nodes.length || 1;
    const cols = Math.max(3, Math.min(8, Math.round(Math.sqrt(total * aspect * 1.15))));
    const stepX = OVERVIEW_NODE.w + OVERVIEW_NODE.gapX;
    for (const zone of AUTH_ZONES) {
        const rows = model.nodes
            .filter((n) => (n.authZone || 'public') === zone.id && n.kind !== 'endpoint')
            .sort((a, b) => (a.route || '').localeCompare(b.route || '') || (a.label || '').localeCompare(b.label || ''));
        if (!rows.length) continue;
        const { chains, rest } = flowClusters(rows, model.edges || []);
        const top = y;
        y += OVERVIEW_NODE.laneHead;
        let col = 0;
        let rowH = 0;
        const wrap = () => { if (col) { y += rowH + OVERVIEW_NODE.gapY; col = 0; rowH = 0; } };
        const place = (node) => {
            if (col >= cols) wrap();
            node.x = col * stepX;
            node.y = y;
            node.w = OVERVIEW_NODE.w;
            node.h = OVERVIEW_NODE.h;
            node.pinned = false;
            width = Math.max(width, node.x + node.w);
            rowH = Math.max(rowH, node.h);
            col += 1;
        };
        for (const chain of chains) {
            if (chain.length > 1 && col > 0 && col + chain.length > cols) wrap();
            chain.forEach(place);
        }
        rest.forEach(place);
        wrap();
        const healthCounts = { live: 0, auth: 0, error: 0, planned: 0 };
        for (const n of rows) {
            const st = n.health?.status || 'planned';
            if (st in healthCounts) healthCounts[st] += 1;
        }
        lanes.push({
            id: zone.id,
            label: zone.label,
            count: rows.length,
            healthCounts,
            x: -14,
            y: top,
            h: y - top - OVERVIEW_NODE.gapY + 14,
        });
        y += OVERVIEW_NODE.laneGap - OVERVIEW_NODE.gapY;
    }
    // Keep any endpoints or unzoned nodes visible at the bottom if present.
    const endpoints = model.nodes.filter((n) => n.kind === 'endpoint');
    if (endpoints.length) {
        const top = y;
        y += OVERVIEW_NODE.laneHead;
        let col = 0;
        for (const n of endpoints) {
            if (col >= cols) { y += NODE.quietH + OVERVIEW_NODE.gapY; col = 0; }
            n.x = col * stepX;
            n.y = y;
            n.w = OVERVIEW_NODE.w;
            n.h = NODE.quietH;
            n.pinned = false;
            width = Math.max(width, n.x + n.w);
            col += 1;
        }
        y += NODE.quietH + OVERVIEW_NODE.gapY;
        lanes.push({ id: 'ajax', label: 'Endpoints', count: endpoints.length, x: -14, y: top, h: y - top - OVERVIEW_NODE.gapY + 14 });
        y += OVERVIEW_NODE.laneGap - OVERVIEW_NODE.gapY;
    }
    for (const lane of lanes) lane.w = width + 28;
    return {
        lanes,
        width,
        height: Math.max(OVERVIEW_NODE.h, y - OVERVIEW_NODE.laneGap + OVERVIEW_NODE.gapY),
        cols,
        large: false,
        altitude: 'overview',
    };
}

// Lanes stacked top to bottom. A connected chain is its own row, with linkGap of open space between cards.
// Pages with no flow stay in a wrapped grid. Compact "not found" cards start a new row. `aspect` is canvas
// width / height so the board fits the viewport about right.
export function layoutIface(model, { aspect = 1.6, pinned = {}, strip = false, mode = 'auto', altitude = 'flows', collapsed = null, treeDirection = 'right' } = {}) {
    if (strip) return layoutStrip(model);
    if (altitude === 'overview') return layoutOverview(model, { aspect });
    const hasHomeRoot = (model.nodes || []).some((n) => n.route === '/');
    const autoUseTree = mode === 'auto' && hasHomeRoot && (model.nodes || []).length >= 6;
    if (mode === 'tree' || autoUseTree) {
        const treeRes = layoutSitemapTree(model, {
            direction: treeDirection,
            collapsed: collapsed instanceof Set ? collapsed : new Set(collapsed || []),
        });
        return applyPinned(model, treeRes, pinned);
    }
    const large = model.nodes.length > MAX_RADIAL_PAGES;
    const hub = mode === 'lanes'
        ? null
        : mode === 'radial'
            ? (hubNode(model.nodes, model.edges || []) || model.nodes[0] || null)
            : (large ? null : hubNode(model.nodes, model.edges || []));
    if (hub) {
        const radial = layoutRadial(model, hub);
        return applyPinned(model, radial, pinned);
    }
    const lanes = [];
    let y = 0, width = NODE.w;
    const counts = LANES.map((l) => model.nodes.filter((n) => n.lane === l.id).length);
    const total = counts.reduce((a, b) => a + b, 0) || 1;
    const idealColumns = Math.round(Math.sqrt(total * aspect * (NODE.h + NODE.gapY) / (NODE.w + NODE.gapX)));
    const cols = Math.max(2, large ? idealColumns : Math.min(8, idealColumns));
    const linkStep = NODE.w + NODE.gapX + NODE.linkGap;
    const gridStep = NODE.w + NODE.gapX;
    const place = (node, x) => {
        const h = large && !node.screenId && !node.shot?.image && node.route && node.lane !== 'ajax'
            ? Math.min(cardHeight(node), 80)
            : cardHeight(node);
        node.x = x;
        node.y = y;
        node.w = NODE.w;
        node.h = h;
        width = Math.max(width, node.x + NODE.w);
        return h;
    };
    for (const lane of LANES) {
        const rows = model.nodes.filter((n) => n.lane === lane.id)
            .sort((a, b) => Number(a.quiet) - Number(b.quiet) || a.label.localeCompare(b.label) || a.route.localeCompare(b.route));
        if (!rows.length) continue;
        const { chains, rest } = large
            ? flowClusters(rows, model.edges || [])
            : flowChains(rows, model.edges || []);
        const top = y;
        y += NODE.laneHead;
        if (large) {
            // Pack linked groups into the same wrapping grid. Giving each cluster its own row
            // made Fit shrink to an unreadable 17% on real projects.
            let col = 0, rowH = 0, quietStarted = false;
            const wrap = () => { if (col) { y += rowH + NODE.gapY; col = 0; rowH = 0; } };
            const put = (node) => {
                if (node.quiet && !quietStarted) { quietStarted = true; wrap(); }
                if (col >= cols) wrap();
                rowH = Math.max(rowH, place(node, col * gridStep));
                col += 1;
            };
            for (const chain of chains) {
                if (chain.length > 1 && col + chain.length > cols) wrap();
                chain.forEach(put);
            }
            rest.forEach(put);
            wrap();
        } else {
            for (const chain of chains) {
                let x = 0, rowH = 0, col = 0;
                for (const node of chain) {
                    if (col >= cols) { y += rowH + NODE.gapY + NODE.linkGap; x = 0; rowH = 0; col = 0; }
                    rowH = Math.max(rowH, place(node, x));
                    x += linkStep;
                    col += 1;
                }
                y += rowH + NODE.gapY + NODE.linkGap;
            }
            let col = 0, rowH = 0, quietStarted = false;
            for (const node of rest) {
                if (node.quiet && !quietStarted) { quietStarted = true; if (col) { y += rowH + NODE.gapY; col = 0; rowH = 0; } }
                if (col >= cols) { y += rowH + NODE.gapY; col = 0; rowH = 0; }
                rowH = Math.max(rowH, place(node, col * gridStep));
                col += 1;
            }
            if (col) y += rowH + NODE.gapY;
        }
        lanes.push({ id: lane.id, label: lane.label, count: rows.length, x: -14, y: top, h: y - top - NODE.gapY + 14 });
        y += NODE.laneGap - NODE.gapY;
    }
    for (const lane of lanes) lane.w = width + 28;
    if (large) untangle(model.nodes, model.edges || []);
    return applyPinned(model, { lanes, width, height: Math.max(NODE.h, y - NODE.laneGap + NODE.gapY), cols, large }, pinned);
}

// Connected groups on real flow edges (shared-nav / overview-star edges are ignored).
function flowClusters(rows, edges) {
    const ids = new Set(rows.map((node) => node.key));
    const byKey = new Map(rows.map((node) => [node.key, node]));
    const adj = new Map(rows.map((node) => [node.key, []]));
    for (const edge of edges) {
        if (edge.chrome || !ids.has(edge.from) || !ids.has(edge.to)) continue;
        adj.get(edge.from).push(edge.to);
        adj.get(edge.to).push(edge.from);
    }
    const byPrefix = new Map();
    for (const node of rows) {
        const prefix = routePrefix(node.route);
        if (!prefix || node.lane === 'guidance') continue;
        const list = byPrefix.get(prefix) || [];
        list.push(node.key);
        byPrefix.set(prefix, list);
    }
    for (const keys of byPrefix.values()) {
        for (let i = 1; i < keys.length; i += 1) {
            adj.get(keys[0]).push(keys[i]);
            adj.get(keys[i]).push(keys[0]);
        }
    }
    const seen = new Set();
    const clusters = [];
    const rest = [];
    for (const node of rows) {
        if (seen.has(node.key)) continue;
        const group = [];
        const queue = [node.key];
        seen.add(node.key);
        while (queue.length) {
            const key = queue.shift();
            group.push(byKey.get(key));
            for (const next of adj.get(key) || []) {
                if (seen.has(next)) continue;
                seen.add(next);
                queue.push(next);
            }
        }
        if (group.length > 1) {
            const chained = flowChains(group, edges);
            if (chained.chains.length === 1 && chained.rest.length === 0) clusters.push(chained.chains[0]);
            else clusters.push(group);
        } else rest.push(node);
    }
    return { chains: clusters, rest };
}

function applyPinned(model, layout, pinned) {
    const pins = pinned && typeof pinned === 'object' ? pinned : {};
    // A pin saved against an older, taller layout or a different lane would stretch or clutter the map.
    const maxX = (layout.width || 0) + NODE.w * 2, maxY = (layout.height || 0) + NODE.h * 2;
    const pinnedNodes = new Set();
    const vacancies = [];
    const laneById = new Map((layout.lanes || []).map((lane) => [lane.id, lane]));
    for (const node of model.nodes) {
        const pin = pins[node.screenKey] || pins[node.key];
        if (!pin || !Number.isFinite(Number(pin.x)) || !Number.isFinite(Number(pin.y))) continue;
        const px = Number(pin.x), py = Number(pin.y);
        if (layout.large && (px > maxX || py > maxY || px < -NODE.w || py < -NODE.h)) continue;
        const lane = laneById.get(node.lane);
        if (lane && (py < lane.y || py + node.h > lane.y + lane.h + 24)) continue;
        if (layout.focus === 'tree') {
            pinnedNodes.add(node);
            vacancies.push({ x: node.x, y: node.y, w: node.w, h: node.h });
        }
        node.x = px;
        node.y = py;
        node.pinned = true;
        layout.width = Math.max(layout.width, node.x + node.w);
        layout.height = Math.max(layout.height, node.y + node.h);
    }
    // Preserve intentional pins. Give displaced cards the nearest usable free
    // slot in their own section, without persisting an automatic move as a pin.
    if (pinnedNodes.size) {
        const visible = model.nodes.filter(n => !layout.hiddenKeys?.has(n.key));
        const overlaps = (a, b) => a.x < b.x + b.w && a.x + a.w > b.x &&
            a.y < b.y + b.h && a.y + a.h > b.y;
        for (const node of visible) {
            if (pinnedNodes.has(node) || ![...pinnedNodes].some(pin => overlaps(node, pin))) continue;
            const section = layout.lanes.find(l => node.x >= l.x && node.x < l.x + l.w &&
                node.y >= l.y && node.y < l.y + l.h);
            if (!section) continue;
            const free = slot => !visible.some(other => other !== node && overlaps(slot, other));
            const slots = vacancies.filter(v => v.x >= section.x && v.x + node.w <= section.x + section.w &&
                v.y >= section.y && v.y + node.h <= section.y + section.h && v.w >= node.w && v.h >= node.h && free(v));
            const distance = v => Math.abs(v.x - node.x) + Math.abs(v.y - node.y);
            const slot = slots.sort((a, b) => distance(a) - distance(b))[0];
            if (slot) { node.x = slot.x; node.y = slot.y; }
        }
    }
    // Sectioned trees have independent horizontal bounds. Only stacked lanes span the canvas.
    if (layout.focus !== 'tree') for (const lane of layout.lanes || []) lane.w = layout.width + 28;
    return layout;
}

// ---- sticky notes ---------------------------------------------------------------------------
export const NOTE = { w: 184, maxText: 2000, maxCount: 200 };
const NOTE_ID = /^[A-Za-z0-9_-]{1,64}$/;

export function cleanNotes(notes) {
    if (!Array.isArray(notes) || notes.length > NOTE.maxCount * 2) return [];
    const out = [];
    const seen = new Set();
    for (const value of notes) {
        if (!value || typeof value !== 'object' || out.length >= NOTE.maxCount) continue;
        const id = String(value.id || '');
        const text = String(value.text ?? '').replace(/\r\n?/g, '\n').trim().slice(0, NOTE.maxText);
        if (!NOTE_ID.test(id) || !text || seen.has(id)) continue;
        const x = Number(value.x), y = Number(value.y);
        if (!Number.isFinite(x) || !Number.isFinite(y) || Math.abs(x) >= 100_000 || Math.abs(y) >= 100_000) continue;
        seen.add(id);
        out.push({ id, text, x: Math.round(x * 100) / 100, y: Math.round(y * 100) / 100 });
    }
    return out;
}

// Layout PUT payload: nodes for card pins and notes for sticky notes travel together.
export function buildLayoutPayload(nodes, notes) {
    return { nodes: nodes && typeof nodes === 'object' ? nodes : {}, notes: cleanNotes(notes) };
}

// Topmost item under a point, ignoring the dragged note so it can never mask its drop target.
export function noteDropTarget(boxes, point, excludeId = null) {
    if (!Array.isArray(boxes) || !point) return null;
    const px = Number(point.x), py = Number(point.y);
    if (!Number.isFinite(px) || !Number.isFinite(py)) return null;
    let found = null;
    for (const box of boxes) {
        if (!box || box.id === excludeId) continue;
        const x = Number(box.x), y = Number(box.y), w = Number(box.w), h = Number(box.h);
        if (![x, y, w, h].every(Number.isFinite) || w <= 0 || h <= 0) continue;
        if (px >= x && px <= x + w && py >= y && py <= y + h) found = box.id;
    }
    return found;
}

// Notes are annotations, never pages: a note-shaped entry never changes the page total.
export function countSitemapPages(nodes) {
    if (!Array.isArray(nodes)) return 0;
    return nodes.filter((node) => node && node.kind !== 'endpoint' && node.lane !== 'guidance'
        && node.kind !== 'note' && node.__note !== true).length;
}

// Stable page id for a new screen (same rule as flow-meta slugId: letters first, 64 max).
export function newScreenSource({
    label,
    route = '',
    id,
    parentId = '',
    backLabel = '',
    backRoute = '',
    shell = '',
    binding = '',
    summaryFields = [],
    states = [],
} = {}) {
    const safe = String(label || 'New page').replace(/["\n\r]/g, '').trim().slice(0, 80) || 'New page';
    const r = routeKey(route.trim().startsWith('/') ? route.trim() : (route.trim() ? `/${route.trim()}` : ''));
    const safeParent = String(parentId || '').replace(/[^A-Za-z0-9_-]/g, '');
    const safeShell = String(shell || '').replace(/["\n\r]/g, '').trim();
    const safeBind = String(binding || '').replace(/["\n\r]/g, '').trim();
    const headerAttrs = [
        `id=${id}`,
        r ? `route=${r}` : '',
        safeParent ? `parent=${safeParent}` : '',
        safeShell ? `project_shell=${JSON.stringify(safeShell)}` : '',
        safeBind ? `bind=${JSON.stringify(safeBind)}` : '',
    ].filter(Boolean).join(' ');
    const lines = [`screen "${safe}" ${headerAttrs}`];
    if (backLabel && backRoute) {
        const cleanBack = String(backLabel).replace(/["\n\r]/g, '').trim();
        const cleanBackRoute = routeKey(String(backRoute).trim());
        if (cleanBack && cleanBackRoute) {
            lines.push(`  link "${cleanBack}" route=${cleanBackRoute}`);
        }
    }
    lines.push(`  heading "${safe}"`);
    if (Array.isArray(summaryFields) && summaryFields.length) {
        lines.push(`  card "Order summary"${safeBind ? ` bind=${JSON.stringify(safeBind)}` : ''}`);
        for (const f of summaryFields) {
            const fl = String(f?.label || '').replace(/["\n\r]/g, '').trim();
            const fb = String(f?.binding || '').replace(/["\n\r]/g, '').trim();
            if (fl) lines.push(`    text "${fl}"${fb ? ` bind=${JSON.stringify(fb)}` : ''}`);
        }
    }
    if (Array.isArray(states) && states.length) {
        for (const st of states) {
            const sName = String(st?.name || '').replace(/[^a-z0-9_-]/gi, '').toLowerCase();
            const sText = String(st?.text || '').replace(/["\n\r]/g, '').trim();
            if (sName && sText) {
                lines.push(`  section "${sName} state" state=${sName}`);
                lines.push(`    text "${sText}"`);
            }
        }
    }
    return `${lines.join('\n')}\n`;
}

// An order is a binding on one page template, never a new page per reference.
export function branchScreenSource({label, route, id, parent}) {
    const options = {label, route, id, parentId: parent?.screenKey || parent?.screenId,
        backLabel: parent?.label ? `Back to ${parent.label.toLowerCase()}` : '', backRoute: parent?.route};
    if (parent?.route !== '/shop/orders' || route !== '/shop/orders/:id/help') return newScreenSource(options);
    return newScreenSource({...options, backLabel:'Back to orders', shell:'signed-in-customer',
        binding:'order.selected', summaryFields:[
            {label:'Order reference', binding:'order.selected.reference'},
            {label:'Payment status', binding:'order.selected.payment_status'},
            {label:'Placed date', binding:'order.selected.created_at'},
        ], states:[
            {name:'denied',text:'Sign in to view your orders.'},
            {name:'missing',text:'Order unavailable'},
            {name:'empty',text:'No order information available.'},
            {name:'loading',text:'Loading order…'},
            {name:'failure',text:'Could not load this order.'},
        ]}).replace(' parent=', ' change=add parent=');
}

export function identifyBranchParent(content, line, key) {
    const lines = content.split('\n');
    if (!/^screen\s/.test(lines[line - 1]) || !/^[a-z][a-z0-9_-]*$/i.test(key)) {
        throw Error('Select an existing page before adding a branch.');
    }
    lines[line - 1] += ' id=' + key;
    return lines.join('\n');
}
