import { readCatalogSnapshot, scheduleCatalogSnapshotWrite } from './local-cache.js';

// Independent sources retain their last successful value when another source fails.
export function createCatalogLoader(api) {
    const values = new Map();
    const fetchedAt = new Map();
    let pending = null;
    const sources = {
        projects: ['/projects', [], 30000],
        sidebarPins: ['/workflows/studio/sidebar/pins', {}, 30000],
        boards: ['/tickets/boards', [], 30000],
        externalBoards: ['/tickets/external-boards', {}, 30000],
        chatsData: ['/agent-conversations?include_archived=true&surface=development', { chats: [] }, 0],
        workflows: ['/workflows?limit=200', [], 10000],
        runs: ['/workflows/active-runs?limit=100', [], 0],
        inboxData: ['/workflows/intake/inbox?limit=100', { items: [] }, 10000],
        automationData: ['/automations', { automations: [] }, 10000],
        skillsData: ['/workflows/skills?limit=500', { skills: [] }, 120000]
    };
    function shouldFetch(key, ttlMs, options, now) {
        if (!options?.background || options?.force) return true;
        if (!values.has(key)) return true;
        if (ttlMs <= 0) return true;
        const mode = options?.workspaceMode || '';
        if (key === 'workflows' && mode === 'workflows') return true;
        if (key === 'automationData' && ['automations', 'automation_rules', 'calendar'].includes(mode)) return true;
        return (now - (fetchedAt.get(key) || 0)) >= ttlMs;
    }
    async function performLoad(options = {}) {
        const now = Date.now();
        const entries = Object.entries(sources);
        const toFetch = entries.filter(([key, [, , ttlMs]]) => shouldFetch(key, ttlMs, options, now));
        const results = await Promise.allSettled(toFetch.map(([, [path]]) => api(path)));
        const errors = [];
        const completedAt = Date.now();
        toFetch.forEach(([key], index) => {
            const result = results[index];
            if (result.status === 'fulfilled') {
                values.set(key, result.value);
                fetchedAt.set(key, completedAt);
            } else {
                errors.push(key);
            }
        });
        const data = {};
        entries.forEach(([key, [, fallback]]) => {
            data[key] = values.has(key) ? values.get(key) : fallback;
        });
        if (!errors.length && toFetch.length > 0) {
            scheduleCatalogSnapshotWrite(data);
        }
        return { ...data, errors };
    }
    return {
        async hydrateFromCache() {
            const cached = await readCatalogSnapshot();
            if (!cached || typeof cached !== 'object') return null;
            for (const key of Object.keys(sources)) {
                if (!values.has(key) && Object.prototype.hasOwnProperty.call(cached, key)) {
                    values.set(key, cached[key]);
                }
            }
            return { ...cached, errors: [], fromCache: true };
        },
        load(options = {}) {
            if (!pending)
                pending = performLoad(options).finally(() => {
                    pending = null;
                });
            return pending;
        },
        invalidate(keys = null) {
            if (!keys) {
                fetchedAt.clear();
                return;
            }
            for (const key of keys) fetchedAt.delete(key);
        }
    };
}
