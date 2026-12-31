// Page screenshot capture lookup for planning workspaces.
// Workspaces may carry live captured screenshots under `interface_shots`;
// nothing is bundled or hardcoded per project.
export const pageCaptureSets = [];

function liveShotSet(workspace) {
    const shots = workspace?.interface_shots;
    if (!shots || typeof shots !== 'object') return { pages: {}, byRoute: {}, quarantined: {} };
    const pages = {};
    const byRoute = {};
    const quarantined = {};
    const norm = (route) => {
        const path = String(route || '').split(/[?#]/)[0].replace(/\/+$/, '') || '/';
        return path.startsWith('/') ? path : `/${path}`;
    };
    for (const [name, meta] of Object.entries(shots)) {
        if (!meta || !(meta.image || meta.thumb)) continue;
        const route = norm(meta.route || meta.url || '');
        if (meta.quarantined === true || meta.identity?.valid === false) {
            const qInfo = {
                name,
                route,
                quarantined: true,
                reason: meta.quarantine_reason || meta.identity?.quarantine_reason || 'identity_mismatch',
                identity: meta.identity || null,
                health: meta.health || null,
            };
            quarantined[name] = qInfo;
            if (route) quarantined[route] = qInfo;
            continue;
        }
        // Older captures can show a login redirect under the requested page's name.
        const status = meta.health?.status_code;
        if (workspace.has_site_map && (meta.current === false || !(status >= 200 && status < 300)
            || meta.health?.redirected_to_login !== false)) continue;
        const shot = {
            image: meta.thumb || (meta.image ? `${meta.image}?thumb=1` : ''),
            full: meta.image || '',
            stencil: meta.stencil || '',
            captured_at: meta.captured_at || '',
            current: meta.current !== false,
            name,
            route,
            concrete_url: meta.concrete_url || meta.url || '',
            health: meta.health && typeof meta.health === 'object' ? meta.health : null,
            identity: meta.identity && typeof meta.identity === 'object' ? meta.identity : null,
        };
        pages[name] = shot;
        if (shot.route) byRoute[shot.route] = shot;
    }
    return { pages, byRoute, quarantined };
}

function pencilThumbSet(workspace, quarantined = {}) {
    const rows = workspace?.interface_thumbnails;
    if (!rows || typeof rows !== 'object') return {};
    const out = {};
    for (const [name, meta] of Object.entries(rows)) {
        if (!meta || meta.status !== 'ready' || !meta.src) continue;
        // Preserve manual .pen scenes, but never serve a capture-derived thumbnail for a quarantined shot.
        if (meta.source !== 'scene' && quarantined[name]) continue;
        const entry = { src: meta.src, key: meta.key || '', status: 'ready', label: 'Pencil draft' };
        if (meta.source) entry.source = meta.source;
        out[name] = entry;
    }
    return out;
}

export function pageCaptureFor(workspace) {
    const live = liveShotSet(workspace);
    const pencil = pencilThumbSet(workspace, live.quarantined);
    for (const [name, page] of Object.entries(live.pages)) if (pencil[name]) page.pencil = pencil[name];
    if (Object.keys(pencil).length) live.pencil = pencil;
    if (workspace?.interface_outlines && Object.keys(workspace.interface_outlines).length)
        live.outlines = workspace.interface_outlines;
    if (!Object.keys(live.pages).length && !live.outlines && !live.pencil && !Object.keys(live.quarantined).length) return null;
    return live;
}
