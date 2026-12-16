import { esc, openDrawer } from './canvas-chrome.js?v=20261103-ifaces3';

const MOVE_LABELS = {
    static: 'Static hold',
    push_in: 'Push in',
    pull_out: 'Pull out',
    orbit_left: 'Orbit left',
    orbit_right: 'Orbit right',
    pan_left: 'Pan left',
    pan_right: 'Pan right',
    crane_up: 'Crane up',
    crane_down: 'Crane down',
    track_left: 'Track left',
    track_right: 'Track right',
};

const QUICK_PROMPTS = [
    { label: 'Wider framing', text: 'Pull camera wider across all shots so more of the stage is visible.' },
    { label: 'Dramatic dark lighting', text: 'Use darker dramatic rim lighting on the scene so glowing accents pop.' },
    { label: 'Orbit smoothly', text: 'Use smooth orbit moves on key reveal shots and push in slowly on the climax.' },
    { label: 'Zoom in closer', text: 'Use tighter 50mm-65mm framing closer to the main subject in each shot.' },
];

export function openBlenderPreviz({
    opener,
    title,
    boardId,
    duration,
    shots,
    boardContext,
    initialState,
    api,
    endpointBase,
    onPrevizReady,
    onKeyframesExported,
    toast,
}) {
    const { drawer } = openDrawer({
        title: 'Blender previz',
        opener,
        className: 'plan-blender-previz',
        html: `
            <div class="plan-previz-body">
                <div class="plan-previz-summary">
                    <strong>${esc(title)}</strong>
                    <span>${shots.length} ${shots.length === 1 ? 'shot' : 'shots'} · ${Number(duration || 0).toFixed(2)} s</span>
                </div>
                <div class="plan-previz-banner" data-previz-banner></div>
                <div class="plan-previz-options">
                    <label>
                        <span>Scene source</span>
                        <select data-previz-source aria-label="Blender scene source"></select>
                    </label>
                    <label>
                        <span>Render engine</span>
                        <select data-previz-engine aria-label="Blender render engine">
                            <option value="eevee" selected>EEVEE (Shaded 3D &amp; glow)</option>
                            <option value="workbench">Workbench (Fast clay blocking)</option>
                        </select>
                    </label>
                    <label class="plan-previz-check">
                        <input type="checkbox" data-previz-hud checked>
                        <span>Director HUD</span>
                    </label>
                    <label class="plan-previz-check">
                        <input type="checkbox" data-previz-ai checked>
                        <span>AI director</span>
                    </label>
                </div>
                <div class="plan-previz-versions" data-previz-versions hidden></div>
                <section class="plan-previz-output" data-previz-output hidden>
                    <div class="plan-previz-tabs" role="tablist" aria-label="Previz outputs">
                        <button type="button" role="tab" aria-selected="true" class="header-button" data-previz-tab="video">Previz video</button>
                        <button type="button" role="tab" aria-selected="false" class="header-button" data-previz-tab="diagram">Camera flow diagram</button>
                    </div>
                    <div class="plan-previz-stage" data-previz-panel="video">
                        <video controls playsinline preload="metadata" tabindex="0" data-previz-video aria-label="Blender previz video"></video>
                        <div class="plan-previz-actions">
                            <a class="header-button" data-previz-dl-mp4 download>Download MP4</a>
                            <button type="button" class="header-button" data-previz-astra-quote>Audit with Astra 6.3</button>
                        </div>
                    </div>
                    <div class="plan-previz-stage" data-previz-panel="diagram" hidden>
                        <img class="plan-previz-diagram" data-previz-diagram alt="Top-down camera and motion flow diagram">
                        <div class="plan-previz-actions">
                            <a class="header-button" data-previz-open-diagram target="_blank" rel="noopener">Open full size</a>
                            <a class="header-button" data-previz-dl-diagram download>Download diagram PNG</a>
                        </div>
                    </div>
                    <p class="plan-previz-hint" data-previz-scene-edits hidden></p>
                    <p class="plan-previz-hint" data-previz-entities hidden></p>
                    <div class="plan-previz-astra-box" data-previz-astra-box hidden></div>
                </section>
                <div class="plan-previz-ai-prompt">
                    <label class="plan-previz-feedback">
                        <span>Tell AI what to change in Blender (cameras, lighting, object motion)</span>
                        <textarea rows="3" data-previz-feedback placeholder="e.g. Make the stage lighting darker dramatic neon, push in closer on Shot 2, or orbit smoothly around HeroOrb."></textarea>
                    </label>
                    <div class="plan-previz-chips" aria-label="Quick AI revision prompts">
                        ${QUICK_PROMPTS.map((q) => `<button type="button" class="header-button plan-previz-chip" data-previz-chip="${esc(q.text)}">${esc(q.label)}</button>`).join('')}
                    </div>
                </div>
                <details class="plan-previz-details" data-previz-shots-details>
                    <summary>Per-shot camera &amp; lens controls</summary>
                    <div class="plan-previz-shots-list" data-previz-shots-list></div>
                    <div class="plan-previz-shots-foot">
                        <button type="button" class="header-button" data-previz-apply-tweaks>Apply camera tweaks (fast)</button>
                    </div>
                </details>
                <details class="plan-previz-details" data-previz-bridge hidden>
                    <summary>Storyboard &amp; Render final bridge</summary>
                    <div class="plan-previz-bridge-body">
                        <label class="plan-previz-check">
                            <input type="checkbox" data-previz-overwrite>
                            <span>Overwrite existing shot images when exporting keyframes</span>
                        </label>
                        <div class="plan-previz-actions">
                            <button type="button" class="header-button" data-previz-export-keyframes>Export keyframes to storyboard</button>
                        </div>
                        <p class="plan-previz-hint">The approved camera move, lens, and motion map is automatically used by Render final.</p>
                    </div>
                </details>
                <details class="plan-previz-details" data-previz-desktop-details hidden>
                    <summary>Advanced · Desktop Blender (optional)</summary>
                    <div class="plan-previz-actions" style="margin-top:8px">
                        <button type="button" class="header-button" data-previz-open-blender>Open in Blender</button>
                        <button type="button" class="header-button" data-previz-rerender>Re-render from edited .blend</button>
                        <a class="header-button" data-previz-dl-blend download>Download .blend</a>
                    </div>
                </details>
            </div>
            <footer>
                <p class="plan-previz-hint" role="status" data-previz-status></p>
                <button type="button" class="header-button primary" data-previz-submit>Render Blender previz</button>
            </footer>
        `,
    });

    const $ = (sel) => drawer.querySelector(sel);
    const bannerEl = $('[data-previz-banner]');
    const sourceSelect = $('[data-previz-source]');
    const engineSelect = $('[data-previz-engine]');
    const hudCheck = $('[data-previz-hud]');
    const aiCheck = $('[data-previz-ai]');
    const versionsEl = $('[data-previz-versions]');
    const outputEl = $('[data-previz-output]');
    const videoEl = $('[data-previz-video]');
    const diagramImg = $('[data-previz-diagram]');
    const sceneEditsEl = $('[data-previz-scene-edits]');
    const entitiesEl = $('[data-previz-entities]');
    const astraBox = $('[data-previz-astra-box]');
    const astraQuoteBtn = $('[data-previz-astra-quote]');
    const feedbackEl = $('[data-previz-feedback]');
    const shotsListEl = $('[data-previz-shots-list]');
    const bridgeEl = $('[data-previz-bridge]');
    const desktopDetailsEl = $('[data-previz-desktop-details]');
    const overwriteCheck = $('[data-previz-overwrite]');
    const statusEl = $('[data-previz-status]');
    const submitBtn = $('[data-previz-submit]');
    const applyTweaksBtn = $('[data-previz-apply-tweaks]');
    const openBlenderBtn = $('[data-previz-open-blender]');
    const rerenderBtn = $('[data-previz-rerender]');
    const exportKfBtn = $('[data-previz-export-keyframes]');

    let state = initialState || { blender: {}, scene_source: {}, available_blends: [], versions: [], latest: null };
    let versions = Array.isArray(state.versions) ? [...state.versions] : [];
    let selected = state.latest || versions.at(-1) || null;
    let activeTab = 'video';
    let busy = false;

    const populateSourceSelect = () => {
        const blends = Array.isArray(state.available_blends) ? state.available_blends : [];
        const options = [];
        if (blends.length) {
            options.push(`<option value="auto">Auto: ${esc(blends[0].name)}</option>`);
            for (const b of blends) {
                const tag = b.source === 'attached' ? 'Attached .blend' : 'Project .blend';
                options.push(`<option value="${esc(b.id)}">${esc(b.name)} (${tag})</option>`);
            }
        }
        options.push('<option value="ai_3d">Build 3D scene from storyboard (AI)</option>');
        sourceSelect.innerHTML = options.join('');
        sourceSelect.value = blends.length ? 'auto' : 'ai_3d';
    };
    populateSourceSelect();

    const mediaUrl = (version, kind, cacheTag = '') => {
        const suffix = cacheTag ? `?t=${encodeURIComponent(cacheTag)}` : '';
        return `/api${endpointBase}/${encodeURIComponent(version)}/media/${kind}${suffix}`;
    };

    const setBusy = (nextBusy, message = '') => {
        busy = nextBusy;
        for (const ctrl of [submitBtn, applyTweaksBtn, openBlenderBtn, rerenderBtn, exportKfBtn, astraQuoteBtn, sourceSelect, engineSelect, hudCheck, aiCheck]) {
            if (ctrl) ctrl.disabled = nextBusy || !state.blender?.available;
        }
        if (!state.blender?.available && !nextBusy) submitBtn.disabled = true;
        if (message) statusEl.textContent = message;
    };

    const switchTab = (tab) => {
        activeTab = tab === 'diagram' ? 'diagram' : 'video';
        for (const btn of drawer.querySelectorAll('[data-previz-tab]')) {
            btn.setAttribute('aria-selected', String(btn.dataset.previzTab === activeTab));
        }
        for (const panel of drawer.querySelectorAll('[data-previz-panel]')) {
            panel.hidden = panel.dataset.previzPanel !== activeTab;
        }
    };

    for (const btn of drawer.querySelectorAll('[data-previz-tab]')) {
        btn.addEventListener('click', () => switchTab(btn.dataset.previzTab));
    }

    for (const chip of drawer.querySelectorAll('[data-previz-chip]')) {
        chip.addEventListener('click', () => {
            const text = chip.dataset.previzChip || '';
            feedbackEl.value = feedbackEl.value.trim() ? `${feedbackEl.value.trim()} ${text}` : text;
            feedbackEl.focus();
        });
    }

    const renderBanner = () => {
        const src = state.scene_source || {};
        const bl = state.blender || {};
        const chosen = sourceSelect ? sourceSelect.value : 'auto';
        const blends = Array.isArray(state.available_blends) ? state.available_blends : [];
        let modeText = 'Scene: 3D scene built from storyboard & Film Bible';
        if (chosen !== 'ai_3d') {
            if (chosen === 'auto' && src.mode === 'blend' && src.blend_name) {
                modeText = `Scene: ${src.blend_name} (${src.object_count || 0} objects)`;
            } else {
                const match = blends.find((b) => b.id === chosen);
                if (match) modeText = `Scene: ${match.name}`;
            }
        }
        const verText = bl.available ? `Blender ${bl.version || 'installed'}` : 'Blender not found';
        bannerEl.innerHTML = `
            <span class="plan-previz-badge${bl.available ? ' is-ready' : ' is-missing'}">${esc(verText)}</span>
            <span class="plan-previz-scene-label">${esc(modeText)}</span>
        `;
        if (!bl.available) {
            statusEl.textContent = 'Install Blender locally (or set BLENDER_BIN) to render 3D previz.';
            submitBtn.disabled = true;
        }
    };
    sourceSelect.addEventListener('change', renderBanner);

    const renderShotControls = () => {
        const specShots = selected?.spec?.shots || [];
        const byKey = new Map(specShots.map((s) => [s.shot_key, s]));
        const blueprintEntities = (selected?.spec?.scene_blueprint?.entities || []).map((e) => e.name).filter(Boolean);
        const sceneObjects = (state.scene_source?.objects || []).map((o) => o.name).filter(Boolean);
        const moves = state.blender?.camera_moves || Object.keys(MOVE_LABELS);

        shotsListEl.innerHTML = shots.map((shot, idx) => {
            const cur = byKey.get(shot.shot_key) || specShots[idx] || {};
            const curMove = cur.camera_move || 'push_in';
            const curLens = Number(cur.lens_mm || 35);
            const curTarget = cur.target_object || '';
            const timing = `${Number(shot.start_s || 0).toFixed(2)}s - ${Number(shot.end_s || 0).toFixed(2)}s`;
            const targetChoices = [...new Set([curTarget, ...blueprintEntities, ...sceneObjects].filter(Boolean))];

            return `
                <div class="plan-previz-shot-row" data-previz-shot-key="${esc(shot.shot_key)}">
                    <div class="plan-previz-shot-head">
                        <strong>S${idx + 1}: ${esc(shot.caption || `Shot ${idx + 1}`)}</strong>
                        <span>${esc(timing)}</span>
                    </div>
                    <div class="plan-previz-shot-fields">
                        <label>Move
                            <select data-shot-move aria-label="Camera move for shot ${idx + 1}">
                                ${moves.map((m) => `<option value="${esc(m)}"${m === curMove ? ' selected' : ''}>${esc(MOVE_LABELS[m] || m)}</option>`).join('')}
                            </select>
                        </label>
                        <label>Lens (mm)
                            <input type="number" min="14" max="200" step="1" value="${esc(String(Math.round(curLens)))}" data-shot-lens aria-label="Lens mm for shot ${idx + 1}">
                        </label>
                        <label>Target
                            <select data-shot-target aria-label="Target object for shot ${idx + 1}">
                                <option value="">Scene center</option>
                                ${targetChoices.map((obj) => `<option value="${esc(obj)}"${obj === curTarget ? ' selected' : ''}>${esc(obj)}</option>`).join('')}
                            </select>
                        </label>
                    </div>
                </div>
            `;
        }).join('');
        applyTweaksBtn.disabled = busy || !state.blender?.available || !shots.length;
    };

    const collectOverrides = () => [...shotsListEl.querySelectorAll('[data-previz-shot-key]')].map((row) => ({
        shot_key: row.dataset.previzShotKey,
        camera_move: row.querySelector('[data-shot-move]')?.value || 'static',
        lens_mm: Number(row.querySelector('[data-shot-lens]')?.value || 35),
        target_object: row.querySelector('[data-shot-target]')?.value || '',
    }));

    const renderAstraReview = (review) => {
        if (!review) {
            astraBox.hidden = true;
            astraBox.innerHTML = '';
            return;
        }
        astraBox.hidden = false;
        const suggestion = String(review.suggested_revision_prompt || '').trim();
        astraBox.innerHTML = `
            <div class="plan-qa-head">
                <strong>GPT-6.3 Astra review</strong>
                <span class="plan-previz-badge">${esc(String(review.overall_score ?? ''))}/100</span>
            </div>
            <p class="plan-previz-hint">${esc(review.summary || '')}</p>
            ${(review.issues || []).length ? `<ul class="plan-qa-issues">${review.issues.slice(0, 4).map((iss) => `<li><strong>${Number(iss.timestamp_s || 0).toFixed(1)}s</strong>: ${esc(iss.detail || '')}</li>`).join('')}</ul>` : ''}
            ${suggestion ? `<div class="plan-previz-actions"><button type="button" class="header-button" data-previz-apply-astra>Apply Astra suggestions in Blender</button></div>` : ''}
        `;
        astraBox.querySelector('[data-previz-apply-astra]')?.addEventListener('click', () => {
            feedbackEl.value = suggestion;
            void runRender({ useAi: true, includeFeedback: true, includeOverrides: false });
        });
    };

    const renderVersionBar = () => {
        if (!versions.length) {
            versionsEl.hidden = true;
            versionsEl.innerHTML = '';
            submitBtn.textContent = 'Render Blender previz';
            return;
        }
        versionsEl.hidden = false;
        versionsEl.innerHTML = `<span class="plan-previz-ver-label">Versions</span>` + versions.map((item) => {
            const active = selected?.version === item.version;
            return `<button type="button" class="header-button plan-previz-ver-chip${active ? ' is-active' : ''}" data-previz-ver="${esc(item.version)}" title="${esc(item.feedback || item.engine || item.version)}">${esc(item.version)}</button>`;
        }).join('');
        for (const btn of versionsEl.querySelectorAll('[data-previz-ver]')) {
            btn.addEventListener('click', () => {
                const found = versions.find((v) => v.version === btn.dataset.previzVer);
                if (found) {
                    selected = found;
                    renderSelected();
                }
            });
        }
        submitBtn.textContent = 'Regenerate with AI';
    };

    const renderSelected = () => {
        renderVersionBar();
        renderShotControls();
        if (!selected || !selected.version) {
            outputEl.hidden = true;
            bridgeEl.hidden = true;
            desktopDetailsEl.hidden = true;
            return;
        }
        outputEl.hidden = false;
        bridgeEl.hidden = false;
        desktopDetailsEl.hidden = false;
        const ver = selected.version;
        const tag = selected.created_at || ver;
        const vidUrl = mediaUrl(ver, 'video', tag);
        const diagUrl = mediaUrl(ver, 'diagram', tag);
        const blendUrl = mediaUrl(ver, 'blend', tag);

        if (videoEl.getAttribute('src') !== vidUrl) videoEl.src = vidUrl;
        diagramImg.src = diagUrl;

        $('[data-previz-dl-mp4]').href = vidUrl;
        $('[data-previz-dl-mp4]').setAttribute('download', `board-${boardId}-${ver}-previz.mp4`);
        $('[data-previz-dl-blend]').href = blendUrl;
        $('[data-previz-dl-blend]').setAttribute('download', `board-${boardId}-${ver}.blend`);
        $('[data-previz-open-diagram]').href = diagUrl;
        $('[data-previz-dl-diagram]').href = diagUrl;
        $('[data-previz-dl-diagram]').setAttribute('download', `board-${boardId}-${ver}-flow-diagram.png`);

        const edits = selected.spec?.scene_edits || {};
        const editParts = [];
        if (edits.lighting?.preset) editParts.push(`Lighting: ${edits.lighting.preset.replaceAll('_', ' ')}`);
        if (edits.objects?.length) editParts.push(`${edits.objects.length} AI scene object edit${edits.objects.length === 1 ? '' : 's'}`);
        sceneEditsEl.textContent = editParts.join(' · ');
        sceneEditsEl.hidden = !editParts.length;

        const entityList = Array.isArray(selected.scene_entities) && selected.scene_entities.length
            ? selected.scene_entities
            : (selected.spec?.scene_blueprint?.entities || []).map((e) => e.name).filter(Boolean);
        if (entityList.length) {
            entitiesEl.textContent = `3D scene objects: ${entityList.slice(0, 10).join(', ')}${entityList.length > 10 ? ', ...' : ''}`;
            entitiesEl.hidden = false;
        } else {
            entitiesEl.hidden = true;
            entitiesEl.textContent = '';
        }

        renderAstraReview(selected.astra_review || null);

        if (selected.engine) engineSelect.value = selected.engine;
        if (typeof selected.hud === 'boolean') hudCheck.checked = selected.hud;
        if (selected.planner_note) {
            const warnPrefix = selected.planner_mode === 'deterministic' && aiCheck.checked ? 'Fallback active: ' : '';
            statusEl.textContent = `${ver}: ${warnPrefix}${selected.planner_note}`;
        }
        switchTab(activeTab);
    };

    const runRender = async ({ useAi, includeFeedback, includeOverrides }) => {
        if (busy || !state.blender?.available) return;
        const feedback = includeFeedback ? feedbackEl.value.trim() : '';
        setBusy(true, 'Running Blender in background and assembling previz MP4...');
        try {
            const created = await api(endpointBase, {
                method: 'POST',
                body: {
                    engine: engineSelect.value,
                    hud: hudCheck.checked,
                    use_ai: useAi,
                    scene_source: sourceSelect ? sourceSelect.value : 'auto',
                    feedback,
                    parent_version: selected?.version || null,
                    duration_s: Number(duration || 5),
                    shots,
                    spec_overrides: includeOverrides ? collectOverrides() : null,
                    board_context: boardContext || '',
                },
            });
            versions = [...versions.filter((v) => v.version !== created.version), created];
            selected = created;
            state.latest = created;
            if (includeFeedback) feedbackEl.value = '';
            renderSelected();
            onPrevizReady?.(created, mediaUrl(created.version, 'video', created.created_at));
            toast?.(`Rendered Blender previz ${created.version}.`, 'success');
        } catch (err) {
            statusEl.textContent = err?.message || 'Blender previz failed.';
            toast?.(statusEl.textContent, 'error');
        } finally {
            setBusy(false);
        }
    };

    astraQuoteBtn.addEventListener('click', async () => {
        if (busy || !selected?.version) return;
        astraQuoteBtn.disabled = true;
        try {
            const quote = await api(`${endpointBase}/${encodeURIComponent(selected.version)}/audit`, {
                method: 'POST',
                body: { dry_run: true },
            });
            if (!quote.available) {
                statusEl.textContent = 'Configure an OpenAI API key in Settings to run GPT-6.3 Astra.';
                return;
            }
            astraBox.hidden = false;
            astraBox.innerHTML = `
                <div class="plan-qa-quote">
                    <span>Audit ${esc(selected.version)} with GPT-6.3 Astra (${esc(quote.cost_label || '~$0.02')})?</span>
                    <button type="button" class="header-button primary" data-previz-astra-confirm>Run Astra audit</button>
                </div>
            `;
            astraBox.querySelector('[data-previz-astra-confirm]')?.addEventListener('click', async () => {
                setBusy(true, 'GPT-6.3 Astra is reviewing Blender previz and audio timing...');
                try {
                    const res = await api(`${endpointBase}/${encodeURIComponent(selected.version)}/audit`, {
                        method: 'POST',
                        body: { dry_run: false },
                    });
                    selected.astra_review = res.review;
                    renderAstraReview(res.review);
                    statusEl.textContent = `${selected.version}: Astra review complete.`;
                } catch (err) {
                    statusEl.textContent = err?.message || 'Astra review failed.';
                    toast?.(statusEl.textContent, 'error');
                } finally {
                    setBusy(false);
                }
            });
        } catch (err) {
            statusEl.textContent = err?.message || 'Could not quote Astra audit.';
        } finally {
            astraQuoteBtn.disabled = false;
        }
    });

    submitBtn.addEventListener('click', () => runRender({
        useAi: aiCheck.checked,
        includeFeedback: true,
        includeOverrides: false,
    }));

    applyTweaksBtn.addEventListener('click', () => runRender({
        useAi: false,
        includeFeedback: false,
        includeOverrides: true,
    }));

    openBlenderBtn.addEventListener('click', async () => {
        if (busy || !selected?.version) return;
        openBlenderBtn.disabled = true;
        try {
            await api(`${endpointBase}/${encodeURIComponent(selected.version)}/open-blender`, { method: 'POST', body: {} });
            toast?.(`Opened ${selected.version} in Blender.`, 'success');
        } catch (err) {
            statusEl.textContent = err?.message || 'Could not launch Blender.';
            toast?.(statusEl.textContent, 'error');
        } finally {
            openBlenderBtn.disabled = false;
        }
    });

    rerenderBtn.addEventListener('click', async () => {
        if (busy || !selected?.version) return;
        const sourceVersion = selected.version;
        setBusy(true, `Re-rendering ${sourceVersion} from saved .blend...`);
        try {
            const created = await api(`${endpointBase}/${encodeURIComponent(sourceVersion)}/rerender`, {
                method: 'POST',
                body: { engine: engineSelect.value, hud: hudCheck.checked },
            });
            versions = [...versions.filter((v) => v.version !== created.version), created];
            selected = created;
            state.latest = created;
            renderSelected();
            onPrevizReady?.(created, mediaUrl(created.version, 'video', created.created_at));
            toast?.(`Re-rendered ${created.version} from ${sourceVersion}.`, 'success');
        } catch (err) {
            statusEl.textContent = err?.message || 'Could not re-render .blend.';
            toast?.(statusEl.textContent, 'error');
        } finally {
            setBusy(false);
        }
    });

    exportKfBtn.addEventListener('click', async () => {
        if (busy || !selected?.version) return;
        setBusy(true, `Rendering clean keyframes for ${selected.version}...`);
        try {
            const res = await api(`${endpointBase}/${encodeURIComponent(selected.version)}/export-keyframes`, {
                method: 'POST',
                body: { overwrite: Boolean(overwriteCheck.checked) },
            });
            const msg = `Exported ${res.exported?.length || 0} keyframes (${res.skipped?.length || 0} skipped).`;
            statusEl.textContent = msg;
            toast?.(msg, 'success');
            await onKeyframesExported?.(res);
        } catch (err) {
            statusEl.textContent = err?.message || 'Could not export keyframes.';
            toast?.(statusEl.textContent, 'error');
        } finally {
            setBusy(false);
        }
    });

    renderBanner();
    renderSelected();
}
