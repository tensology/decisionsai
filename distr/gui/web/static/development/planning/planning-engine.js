/**
 * Self-Improving Planning Engine UI (Operate mode, --studio-* tokens).
 *
 * Sub-views:
 *   1. graph   - Interactive Page Graph with altitude filter and node drill-down
 *   2. dsl     - Planning DSL editor + live Visual Fidelity Preview / OpenPencil Scene
 *   3. tickets - Compiled one-shot Ticket Contracts + Complexity Routing Manifest
 *   4. swarm   - Wave-gated Swarm dispatch progress + Opt-In Cross-Model Review
 */

const SUBVIEWS = [
    { id: 'graph', label: 'Page Graph' },
    { id: 'dsl', label: 'DSL & Preview' },
    { id: 'tickets', label: 'Tickets & Routing' },
    { id: 'swarm', label: 'Swarm & Review' },
];

export function mountPlanningEngine(container, session, { api, esc }) {
    if (!container || !session?.id) return;
    const base = `/workflows/studio/plan-workspaces/${encodeURIComponent(session.id)}/engine`;

    const state = {
        view: session._peView || 'graph',
        loading: true,
        busy: false,
        error: '',
        notice: '',
        initialized: false,
        revision: 0,
        dslSource: '',
        spec: null,
        graph: null,
        issues: [],
        telemetry: null,
        altitudeFilter: 'all',
        selectedPageKey: '',
        drilldown: null,
        previewState: 'default',
        previewMode: 'html', // 'html' | 'scene'
        previewData: null,
        compiled: null,
        swarmRuns: [],
        reviewOptIn: false,
        reviewContractKey: '',
        reviewResult: null,
    };

    const setNotice = (msg) => {
        state.notice = msg || '';
        const el = container.querySelector('#pe-notice');
        if (el) {
            el.textContent = state.notice;
            el.hidden = !state.notice;
        }
    };

    async function loadState() {
        state.loading = true;
        state.error = '';
        render();
        try {
            const data = await api(`${base}/state`);
            state.initialized = Boolean(data.initialized);
            state.revision = Number(data.revision || 0);
            state.dslSource = data.dsl_source || '';
            state.spec = data.spec || null;
            state.graph = data.graph || null;
            state.issues = Array.isArray(data.issues) ? data.issues : [];
            state.telemetry = data.telemetry || null;
            if (!state.selectedPageKey && state.graph?.nodes?.length) {
                state.selectedPageKey = state.graph.nodes[0].id;
            }
            if (state.initialized) {
                await Promise.allSettled([loadContracts(), loadSwarmRuns()]);
            }
        } catch (err) {
            state.error = err?.message || 'Could not load Planning Engine state.';
        } finally {
            state.loading = false;
            render();
            if (state.initialized && state.view === 'dsl' && state.selectedPageKey) {
                loadPreview(state.selectedPageKey, state.previewState);
            }
        }
    }

    async function loadContracts() {
        try {
            const res = await api(`${base}/contracts`);
            if (res?.contracts?.length) {
                if (!state.compiled) {
                    state.compiled = { contracts: res.contracts, waves: [], routing_manifest: null };
                } else {
                    state.compiled.contracts = res.contracts;
                }
                if (!state.reviewContractKey) {
                    state.reviewContractKey = res.contracts[0].contract_key;
                }
            }
        } catch {
            // Optional on first load
        }
    }

    async function loadSwarmRuns() {
        try {
            const res = await api(`${base}/swarm/runs?limit=10`);
            state.swarmRuns = Array.isArray(res?.runs) ? res.runs : [];
        } catch {
            state.swarmRuns = [];
        }
    }

    async function loadDrilldown(pageKey) {
        if (!pageKey) return;
        state.selectedPageKey = pageKey;
        try {
            state.drilldown = await api(`${base}/graph/node/${encodeURIComponent(pageKey)}`);
        } catch {
            state.drilldown = null;
        }
        render();
    }

    async function loadPreview(pageKey, previewState = 'default') {
        if (!pageKey || !state.initialized) return;
        state.selectedPageKey = pageKey;
        state.previewState = previewState;
        try {
            state.previewData = await api(
                `${base}/preview/${encodeURIComponent(pageKey)}?state=${encodeURIComponent(previewState)}`
            );
        } catch (err) {
            state.previewData = null;
            setNotice(err?.message || 'Could not render page preview.');
        }
        render();
    }

    async function saveDsl({ dryRun = false } = {}) {
        const editor = container.querySelector('#pe-dsl-editor');
        const source = editor ? editor.value : state.dslSource;
        state.dslSource = source;
        state.busy = true;
        state.error = '';
        render();
        try {
            const res = await api(`${base}/dsl`, {
                method: 'PUT',
                body: JSON.stringify({
                    dsl_source: source,
                    expected_revision: dryRun ? null : (state.initialized ? state.revision : 0),
                    dry_run: dryRun,
                }),
            });
            state.issues = Array.isArray(res.issues) ? res.issues : [];
            if (!dryRun) {
                state.initialized = true;
                state.revision = Number(res.revision || state.revision + 1);
                state.dslSource = res.dsl_source || source;
                state.spec = res.spec || state.spec;
                state.graph = await api(`${base}/graph`);
                if (!state.selectedPageKey && state.graph?.nodes?.length) {
                    state.selectedPageKey = state.graph.nodes[0].id;
                }
                setNotice(`Saved plan rev ${state.revision} (${res.elapsed_ms || 0}ms).`);
                if (state.selectedPageKey) {
                    await loadPreview(state.selectedPageKey, state.previewState);
                }
            } else {
                setNotice(`DSL valid (${state.issues.length} warning(s)).`);
            }
        } catch (err) {
            state.error = err?.message || 'DSL validation failed.';
            if (Array.isArray(err?.data?.issues)) {
                state.issues = err.data.issues;
            }
        } finally {
            state.busy = false;
            render();
        }
    }

    async function compileContracts({ commit = false } = {}) {
        state.busy = true;
        state.error = '';
        render();
        try {
            const res = await api(`${base}/compile`, {
                method: 'POST',
                body: JSON.stringify({ commit_to_kanban: commit }),
            });
            state.compiled = res;
            if (!state.reviewContractKey && res?.contracts?.length) {
                state.reviewContractKey = res.contracts[0].contract_key;
            }
            setNotice(
                commit
                    ? `Committed ${res.committed_tickets?.length || 0} contracts to Kanban.`
                    : `Compiled ${res.contracts?.length || 0} contracts across ${res.waves?.length || 0} waves.`
            );
        } catch (err) {
            state.error = err?.message || 'Could not compile ticket contracts.';
        } finally {
            state.busy = false;
            render();
        }
    }

    async function dispatchSwarm({ dryRun = true } = {}) {
        state.busy = true;
        state.error = '';
        render();
        try {
            const res = await api(`${base}/swarm/dispatch`, {
                method: 'POST',
                body: JSON.stringify({ dry_run: dryRun, max_workers: 4, create_threads: !dryRun }),
            });
            await loadSwarmRuns();
            await loadContracts();
            setNotice(
                `Swarm ${res.run_key}: ${res.status} (${res.progress?.completed || 0}/${res.progress?.total || 0} completed).`
            );
        } catch (err) {
            state.error = err?.message || 'Swarm dispatch failed.';
        } finally {
            state.busy = false;
            render();
        }
    }

    async function runReview() {
        if (!state.reviewContractKey) return;
        state.busy = true;
        state.error = '';
        render();
        try {
            const renderedHtml = state.previewData?.html || '';
            const res = await api(`${base}/review`, {
                method: 'POST',
                body: JSON.stringify({
                    contract_key: state.reviewContractKey,
                    opt_in: Boolean(state.reviewOptIn),
                    file_correction_ticket: true,
                    built_output: {
                        rendered_html: renderedHtml,
                        test_passed: true,
                    },
                }),
            });
            state.reviewResult = res;
            setNotice(
                res.skipped
                    ? res.reason || 'Cross-model review skipped.'
                    : `Review verdict: ${res.verdict} (${res.reviewer_model || 'reviewer'}).`
            );
        } catch (err) {
            state.error = err?.message || 'Cross-model review failed.';
        } finally {
            state.busy = false;
            render();
        }
    }

    function renderGraphSvg() {
        const graph = state.graph;
        if (!graph || !graph.nodes?.length) {
            return '<div class="pe-empty">No pages in graph yet.</div>';
        }
        const nodes = state.altitudeFilter === 'all'
            ? graph.nodes
            : graph.nodes.filter((n) => String(n.altitude) === String(state.altitudeFilter));
        const byId = new Map(nodes.map((n) => [n.id, n]));
        const edges = (graph.edges || []).filter((e) => byId.has(e.source) && byId.has(e.target));
        const w = Math.max(680, graph.canvas?.width || 720);
        const h = Math.max(340, graph.canvas?.height || 360);

        const edgeSvg = edges.map((e) => {
            const s = byId.get(e.source);
            const t = byId.get(e.target);
            const x1 = s.x + s.width / 2;
            const y1 = s.y + s.height;
            const x2 = t.x + t.width / 2;
            const y2 = t.y;
            const midY = (y1 + y2) / 2;
            const stroke = e.kind === 'data_flow' ? 'var(--studio-accent)' : (e.kind === 'dependency' ? 'var(--studio-amber)' : 'var(--studio-line)');
            const dash = e.kind === 'link' ? ' stroke-dasharray="4 4"' : '';
            return `<path d="M${x1},${y1} C${x1},${midY} ${x2},${midY} ${x2},${y2}" fill="none" stroke="${stroke}" stroke-width="1.6"${dash} marker-end="url(#pe-arrow)" />`;
        }).join('');

        const nodeSvg = nodes.map((n) => {
            const selected = n.id === state.selectedPageKey;
            const border = selected ? 'var(--studio-accent)' : 'var(--studio-line-soft)';
            const statesLabel = `${n.states_defined?.length || 0}/3 states`;
            return `<g class="pe-graph-node${selected ? ' selected' : ''}" data-pe-node="${esc(n.id)}" tabindex="0" role="button" aria-label="Inspect page ${esc(n.title)}">
                <rect x="${n.x}" y="${n.y}" width="${n.width}" height="${n.height}" rx="10" fill="var(--studio-raised)" stroke="${border}" stroke-width="${selected ? '2' : '1'}" />
                <text x="${n.x + 12}" y="${n.y + 24}" fill="var(--studio-text)" font-size="13" font-weight="600">${esc(n.title.slice(0, 24))}</text>
                <text x="${n.x + 12}" y="${n.y + 44}" fill="var(--studio-accent-light)" font-size="11" font-family="var(--studio-mono)">${esc(n.route.slice(0, 26))}</text>
                <text x="${n.x + 12}" y="${n.y + 68}" fill="var(--studio-muted)" font-size="11">Alt ${n.altitude} · Wave ${n.wave_index} · ${n.element_count} els</text>
                <text x="${n.x + 12}" y="${n.y + 88}" fill="${n.missing_states?.length ? 'var(--studio-warning-text)' : 'var(--studio-success-text)'}" font-size="11">${esc(statesLabel)}${n.auth ? ' · Auth' : ''}</text>
            </g>`;
        }).join('');

        return `<svg class="pe-graph-svg" viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" role="img" aria-label="Page Graph overview map">
            <defs>
                <marker id="pe-arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                    <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--studio-muted)" />
                </marker>
            </defs>
            ${edgeSvg}
            ${nodeSvg}
        </svg>`;
    }

    function renderGraphView() {
        const altitudes = state.graph?.altitudes || [];
        const altChips = [
            `<button type="button" class="pe-chip${state.altitudeFilter === 'all' ? ' active' : ''}" data-pe-alt="all">All (${state.graph?.nodes?.length || 0})</button>`,
            ...altitudes.map((a) => `<button type="button" class="pe-chip${String(state.altitudeFilter) === String(a.altitude) ? ' active' : ''}" data-pe-alt="${a.altitude}">${esc(a.label)} (${a.count})</button>`),
        ].join('');

        const dd = state.drilldown;
        const inspectorHtml = dd
            ? `<aside class="pe-inspector" aria-label="Page drill-down">
                <div class="pe-inspector-head">
                    <div><strong>${esc(dd.page.title)}</strong><code>${esc(dd.page.route)}</code></div>
                    <button type="button" class="pe-btn pe-btn-primary" data-pe-open-preview="${esc(dd.page.key)}">Preview</button>
                </div>
                <div class="pe-kv"><span>Altitude</span><strong>${dd.node.altitude}</strong></div>
                <div class="pe-kv"><span>Wave</span><strong>${dd.node.wave_index}</strong></div>
                <div class="pe-kv"><span>Auth</span><strong>${dd.page.auth ? 'Required' : 'Public'}</strong></div>
                <div class="pe-kv"><span>Sections</span><strong>${dd.page.sections.length} (${dd.node.element_count} elements)</strong></div>
                <div class="pe-inspector-block">
                    <h4>States</h4>
                    ${Object.entries(dd.page.states || {}).map(([k, v]) => `<div class="pe-state-line"><code>${esc(k)}</code><span>${esc(v)}</span></div>`).join('') || '<span class="pe-muted">None defined</span>'}
                </div>
                <div class="pe-inspector-block">
                    <h4>Edges</h4>
                    <div class="pe-muted">In: ${dd.incoming_edges.length} · Out: ${dd.outgoing_edges.length}</div>
                </div>
            </aside>`
            : '<aside class="pe-inspector"><p class="pe-muted">Select any page node to inspect its sections, states, and dependencies.</p></aside>';

        return `<div class="pe-subbar"><div class="pe-chips" role="group" aria-label="Altitude filter">${altChips}</div></div>
            <div class="pe-graph-layout">
                <div class="pe-graph-canvas">${renderGraphSvg()}</div>
                ${inspectorHtml}
            </div>`;
    }

    function renderDslView() {
        const pages = state.graph?.nodes || [];
        const pageOptions = pages.map((p) => `<option value="${esc(p.id)}"${p.id === state.selectedPageKey ? ' selected' : ''}>${esc(p.title)} (${esc(p.route)})</option>`).join('');
        const stateBtns = ['default', 'loading', 'empty', 'error'].map((st) => (
            `<button type="button" class="pe-chip${state.previewState === st ? ' active' : ''}" data-pe-pstate="${st}">${st}</button>`
        )).join('');
        const issueHtml = state.issues.length
            ? `<ul class="pe-issues">${state.issues.map((i) => `<li class="pe-issue-${esc(i.severity)}"><code>${esc(i.axis)}/${esc(i.code)}</code> ${esc(i.message)}</li>`).join('')}</ul>`
            : '';

        const previewPane = state.previewMode === 'scene'
            ? `<pre class="pe-scene-json">${esc(JSON.stringify(state.previewData?.scene || {}, null, 2))}</pre>`
            : (state.previewData?.html
                ? `<iframe class="pe-preview-frame" title="Rendered page preview" sandbox="allow-same-origin" srcdoc="${esc(state.previewData.html)}"></iframe>`
                : '<div class="pe-empty">Save DSL and select a page to render its live component preview.</div>');

        return `<div class="pe-split">
            <div class="pe-pane">
                <div class="pe-pane-bar">
                    <strong>Planning DSL</strong>
                    <div class="pe-btn-group">
                        <button type="button" class="pe-btn pe-btn-secondary" data-pe-validate ${state.busy ? 'disabled' : ''}>Validate</button>
                        <button type="button" class="pe-btn pe-btn-primary" data-pe-save-dsl ${state.busy ? 'disabled' : ''}>${state.busy ? 'Saving...' : 'Save DSL'}</button>
                    </div>
                </div>
                <textarea id="pe-dsl-editor" class="pe-dsl-editor" spellcheck="false" aria-label="Planning DSL editor">${esc(state.dslSource)}</textarea>
                ${issueHtml}
            </div>
            <div class="pe-pane">
                <div class="pe-pane-bar">
                    <select class="pe-select" id="pe-preview-page" aria-label="Preview page">${pageOptions}</select>
                    <div class="pe-chips">${stateBtns}</div>
                    <div class="pe-chips">
                        <button type="button" class="pe-chip${state.previewMode === 'html' ? ' active' : ''}" data-pe-pmode="html">HTML</button>
                        <button type="button" class="pe-chip${state.previewMode === 'scene' ? ' active' : ''}" data-pe-pmode="scene">Scene</button>
                    </div>
                </div>
                <div class="pe-preview-wrap">${previewPane}</div>
            </div>
        </div>`;
    }

    function renderTicketsView() {
        const contracts = state.compiled?.contracts || [];
        const manifest = state.compiled?.routing_manifest;
        const manifestBar = manifest
            ? `<div class="pe-manifest-bar">
                <span>Low: <strong>${manifest.tier_counts.low}</strong></span>
                <span>Medium: <strong>${manifest.tier_counts.medium}</strong></span>
                <span>High: <strong>${manifest.tier_counts.high}</strong></span>
                <span>Est. Cost: <strong>$${manifest.total_estimated_cost_usd}</strong> / $${manifest.budget_cap_usd}</span>
                <span class="pe-badge ${manifest.within_budget ? 'ok' : 'err'}">${manifest.within_budget ? 'WITHIN BUDGET' : 'OVER BUDGET'}</span>
            </div>`
            : '';

        const rows = contracts.map((c) => {
            const route = c.routing || {};
            const deps = (c.depends_on || []).join(', ') || 'None';
            return `<tr>
                <td><code>W${c.wave_index}</code></td>
                <td><strong>${esc(c.title)}</strong><div class="pe-muted">${esc(c.contract_key)}</div></td>
                <td><span class="pe-badge tier-${esc(c.complexity)}">${esc(c.complexity)}</span></td>
                <td><code>${esc(route.backend || '-')}/${esc(route.model || '-')}</code></td>
                <td class="pe-muted">${esc(deps)}</td>
                <td><span class="pe-badge">${esc(c.status || 'compiled')}</span></td>
            </tr>`;
        }).join('');

        return `<div class="pe-subbar">
                <div class="pe-btn-group">
                    <button type="button" class="pe-btn pe-btn-secondary" data-pe-compile ${state.busy ? 'disabled' : ''}>Compile Preview</button>
                    <button type="button" class="pe-btn pe-btn-primary" data-pe-commit ${state.busy ? 'disabled' : ''}>Commit to Kanban</button>
                </div>
            </div>
            ${manifestBar}
            ${contracts.length
                ? `<div class="pe-table-wrap"><table class="pe-table"><thead><tr><th>Wave</th><th>Contract</th><th>Complexity</th><th>Route</th><th>Depends On</th><th>Status</th></tr></thead><tbody>${rows}</tbody></table></div>`
                : '<div class="pe-empty">Click Compile Preview to generate dependency-ordered one-shot ticket contracts.</div>'}`;
    }

    function renderSwarmView() {
        const contracts = state.compiled?.contracts || [];
        const latest = state.swarmRuns[0] || null;
        const wavesHtml = latest
            ? (latest.waves || []).map((w) => `<div class="pe-wave-card">
                <div class="pe-wave-head"><strong>Wave ${w.wave}</strong><span>${w.completed} done · ${w.failed} failed · ${w.blocked} blocked</span></div>
                <div class="pe-wave-items">${(w.items || []).map((it) => `<span class="pe-badge st-${esc(it.status)}">${esc(it.contract_key)}: ${esc(it.status)}</span>`).join('')}</div>
            </div>`).join('')
            : '<div class="pe-empty">No swarm runs yet. Run a Dry-Run Swarm to verify wave ordering and dependency gates.</div>';

        const contractOptions = contracts.map((c) => `<option value="${esc(c.contract_key)}"${c.contract_key === state.reviewContractKey ? ' selected' : ''}>${esc(c.title)}</option>`).join('');
        const rev = state.reviewResult;
        const reviewHtml = rev
            ? `<div class="pe-review-result">
                <strong>Verdict: ${esc(rev.verdict)}</strong>
                ${rev.reviewer_model ? `<span class="pe-muted">Reviewer: ${esc(rev.reviewer_model)}</span>` : ''}
                ${rev.correction_ticket_id ? `<span class="pe-badge warn">Correction ticket #${rev.correction_ticket_id}</span>` : ''}
                ${(rev.divergences || []).map((d) => `<div class="pe-issue-error"><code>${esc(d.code)}</code> ${esc(d.detail)}</div>`).join('')}
            </div>`
            : '';

        return `<div class="pe-subbar">
                <div class="pe-btn-group">
                    <button type="button" class="pe-btn pe-btn-secondary" data-pe-swarm-dry ${state.busy ? 'disabled' : ''}>Dry-Run Swarm</button>
                    <button type="button" class="pe-btn pe-btn-primary" data-pe-swarm-live ${state.busy ? 'disabled' : ''}>Dispatch Swarm</button>
                </div>
            </div>
            <div class="pe-waves-list">${wavesHtml}</div>
            <section class="pe-review-box" aria-label="Cross-model review">
                <div class="pe-review-head">
                    <strong>Cross-Model Review (Opt-In Polish)</strong>
                    <label class="pe-check"><input type="checkbox" id="pe-review-optin" ${state.reviewOptIn ? 'checked' : ''} /> Enable paid cross-model review</label>
                </div>
                <div class="pe-review-controls">
                    <select class="pe-select" id="pe-review-contract" aria-label="Contract to review">${contractOptions}</select>
                    <button type="button" class="pe-btn pe-btn-secondary" data-pe-run-review ${state.busy || !contracts.length ? 'disabled' : ''}>Inspect Against Contract</button>
                </div>
                ${reviewHtml}
            </section>`;
    }

    function render() {
        const readiness = state.graph?.readiness;
        const readinessHtml = readiness
            ? `<div class="pe-readiness" title="Four-axis readiness score">
                <span>Sitemap ${readiness.sitemap}%</span>
                <span>Elements ${readiness.elements}%</span>
                <span>Design ${readiness.design}%</span>
                <span>Behaviour ${readiness.behaviour}%</span>
            </div>`
            : '';

        const navHtml = SUBVIEWS.map((sv) => (
            `<button type="button" class="pe-subtab${state.view === sv.id ? ' active' : ''}" data-pe-view="${sv.id}" aria-pressed="${state.view === sv.id}">${sv.label}</button>`
        )).join('');

        let bodyHtml = '';
        if (state.loading) {
            bodyHtml = '<div class="pe-empty" role="status">Loading Planning Engine...</div>';
        } else if (!state.initialized && state.view !== 'dsl') {
            bodyHtml = `<div class="pe-empty">
                <strong>Initialize the structured Planning Engine</strong>
                <p class="pe-muted">Define your Sitemap, Page Elements, Design Tokens, and Behaviour in Planning DSL to generate a live Page Graph and one-shot ticket contracts.</p>
                <div class="pe-btn-group">
                    <button type="button" class="pe-btn pe-btn-primary" data-pe-init-starter>Initialize Starter Plan</button>
                    <button type="button" class="pe-btn pe-btn-secondary" data-pe-view="dsl">Edit DSL First</button>
                </div>
            </div>`;
        } else if (state.view === 'graph') {
            bodyHtml = renderGraphView();
        } else if (state.view === 'dsl') {
            bodyHtml = renderDslView();
        } else if (state.view === 'tickets') {
            bodyHtml = renderTicketsView();
        } else {
            bodyHtml = renderSwarmView();
        }

        container.innerHTML = `<div class="pe-studio">
            <div class="pe-toolbar">
                <div class="pe-subtabs" role="tablist" aria-label="Planning Engine views">${navHtml}</div>
                ${readinessHtml}
                <span class="pe-rev">rev ${state.revision}</span>
            </div>
            ${state.error ? `<div class="pe-alert error" role="alert"><span>${esc(state.error)}</span><button type="button" class="pe-btn pe-btn-ghost" data-pe-retry>Retry</button></div>` : ''}
            <div class="pe-notice" id="pe-notice" role="status" aria-live="polite"${state.notice ? '' : ' hidden'}>${esc(state.notice)}</div>
            <div class="pe-body">${bodyHtml}</div>
        </div>`;

        bind();
    }

    function bind() {
        container.querySelectorAll('[data-pe-view]').forEach((btn) => {
            btn.addEventListener('click', () => {
                state.view = btn.dataset.peView;
                session._peView = state.view;
                render();
                if (state.view === 'dsl' && state.initialized && state.selectedPageKey && !state.previewData) {
                    loadPreview(state.selectedPageKey, state.previewState);
                }
            });
        });
        container.querySelector('[data-pe-retry]')?.addEventListener('click', () => loadState());
        container.querySelector('[data-pe-init-starter]')?.addEventListener('click', () => saveDsl({ dryRun: false }));
        container.querySelector('[data-pe-validate]')?.addEventListener('click', () => saveDsl({ dryRun: true }));
        container.querySelector('[data-pe-save-dsl]')?.addEventListener('click', () => saveDsl({ dryRun: false }));
        container.querySelector('[data-pe-compile]')?.addEventListener('click', () => compileContracts({ commit: false }));
        container.querySelector('[data-pe-commit]')?.addEventListener('click', () => compileContracts({ commit: true }));
        container.querySelector('[data-pe-swarm-dry]')?.addEventListener('click', () => dispatchSwarm({ dryRun: true }));
        container.querySelector('[data-pe-swarm-live]')?.addEventListener('click', () => dispatchSwarm({ dryRun: false }));
        container.querySelector('[data-pe-run-review]')?.addEventListener('click', () => runReview());

        container.querySelectorAll('[data-pe-alt]').forEach((btn) => {
            btn.addEventListener('click', () => {
                state.altitudeFilter = btn.dataset.peAlt;
                render();
            });
        });
        container.querySelectorAll('[data-pe-node]').forEach((node) => {
            node.addEventListener('click', () => loadDrilldown(node.dataset.peNode));
            node.addEventListener('keydown', (ev) => {
                if (ev.key === 'Enter' || ev.key === ' ') {
                    ev.preventDefault();
                    loadDrilldown(node.dataset.peNode);
                }
            });
        });
        container.querySelector('[data-pe-open-preview]')?.addEventListener('click', (ev) => {
            const pk = ev.currentTarget.dataset.peOpenPreview;
            state.view = 'dsl';
            session._peView = 'dsl';
            loadPreview(pk, 'default');
        });
        container.querySelector('#pe-preview-page')?.addEventListener('change', (ev) => {
            loadPreview(ev.target.value, state.previewState);
        });
        container.querySelectorAll('[data-pe-pstate]').forEach((btn) => {
            btn.addEventListener('click', () => loadPreview(state.selectedPageKey, btn.dataset.pePstate));
        });
        container.querySelectorAll('[data-pe-pmode]').forEach((btn) => {
            btn.addEventListener('click', () => {
                state.previewMode = btn.dataset.pePmode;
                render();
            });
        });
        container.querySelector('#pe-review-optin')?.addEventListener('change', (ev) => {
            state.reviewOptIn = Boolean(ev.target.checked);
        });
        container.querySelector('#pe-review-contract')?.addEventListener('change', (ev) => {
            state.reviewContractKey = ev.target.value;
        });
    }

    loadState();
}
