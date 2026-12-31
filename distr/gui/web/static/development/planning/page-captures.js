// Page screenshot capture lookup for planning workspaces.
// Workspaces may carry live captured screenshots under `interface_shots`;
// nothing is bundled or hardcoded per project.
export const pageCaptureSets = [];

function liveShotSet(workspace) {
    const shots = workspace?.interface_shots;
    if (!shots || typeof shots !== 'object') return { pages: {}, byRoute: {} };
    const pages = {};
    const byRoute = {};
    const norm = (route) => {
        const path = String(route || '').split(/[?#]/)[0].replace(/\/+$/, '') || '/';
        return path.startsWith('/') ? path : `/${path}`;
    };
    for (const [name, meta] of Object.entries(shots)) {
        if (!meta || !(meta.image || meta.thumb)) continue;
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
            route: norm(meta.route || meta.url || ''),
            concrete_url: meta.concrete_url || meta.url || '',
            health: meta.health && typeof meta.health === 'object' ? meta.health : null,
        };
        pages[name] = shot;
        if (shot.route) byRoute[shot.route] = shot;
    }
    return { pages, byRoute };
}

function pencilThumbSet(workspace) {
    const rows = workspace?.interface_thumbnails;
    if (!rows || typeof rows !== 'object') return {};
    const out = {};
    for (const [name, meta] of Object.entries(rows)) {
        if (!meta || meta.status !== 'ready' || !meta.src) continue;
        out[name] = { src: meta.src, key: meta.key || '', status: 'ready', label: 'Pencil draft' };
    }
    return out;
}

export function pageCaptureFor(workspace) {
    const live = liveShotSet(workspace);
    const pencil = pencilThumbSet(workspace);
    for (const [name, page] of Object.entries(live.pages)) if (pencil[name]) page.pencil = pencil[name];
    if (Object.keys(pencil).length) live.pencil = pencil;
    if (workspace?.interface_outlines && Object.keys(workspace.interface_outlines).length)
        live.outlines = workspace.interface_outlines;
    if (!Object.keys(live.pages).length && !live.outlines && !live.pencil) return null;
    return live;
}
