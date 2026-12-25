// Lightweight render/patch instrumentation for the Development UI.
// Exposed on window.DecisionsRenderMetrics for Playwright/perf probes.
const records = new Map();
let total = 0;

export function recordRender(component, fields = {}) {
    const name = String(component || 'component');
    const durationMs = Number(fields.durationMs || 0);
    const row = records.get(name) || {
        renders: 0, totalMs: 0, maxMs: 0, patches: 0,
        inserted: 0, updated: 0, removed: 0, fullWrites: 0,
    };
    row.renders += 1;
    row.totalMs += durationMs;
    row.maxMs = Math.max(row.maxMs, durationMs);
    if (fields.patch) row.patches += 1;
    if (fields.fullWrite) row.fullWrites += 1;
    row.inserted += Number(fields.inserted || 0);
    row.updated += Number(fields.updated || 0);
    row.removed += Number(fields.removed || 0);
    records.set(name, row);
    total += 1;
}

export function renderMetricsSnapshot() {
    const components = {};
    for (const [name, row] of records.entries()) {
        components[name] = { ...row, avgMs: row.renders ? Number((row.totalMs / row.renders).toFixed(3)) : 0 };
    }
    return { totalRenders: total, components };
}

export function resetRenderMetrics() {
    records.clear();
    total = 0;
}

if (typeof window !== 'undefined') {
    window.DecisionsRenderMetrics = {
        record: recordRender,
        snapshot: renderMetricsSnapshot,
        reset: resetRenderMetrics,
    };
}
