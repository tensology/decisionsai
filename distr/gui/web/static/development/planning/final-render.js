import { esc, openDrawer } from './canvas-chrome.js?v=20261103-ifaces3';

export function openFinalRender({
    opener,
    title,
    models = [],
    duration = 0,
    shots = [],
    candidates = [],
    defaultRefs = [],
    context = '',
    audio = '',
    audioLayerCount = 0,
    textLayerCount = 0,
    closing = null,
    latest = null,
    versions: initialVersions = [],
    director = null,
    api = null,
    endpointBase = '',
    submit = null,
    videoUrl = null,
    onFinalReady = null,
    onPromoted = null,
    initialPatchRange = null,
    toast = null,
}) {
    const videoModels = models.filter((model) => model.kind === 'video');
    const audioParts = [
        audio ? esc(audio) : '',
        audioLayerCount ? `${audioLayerCount} audio ${audioLayerCount === 1 ? 'layer' : 'layers'}` : '',
    ].filter(Boolean);
    const audioNote = audioParts.length ? ` Final assembly mixes ${audioParts.join(' + ')}.` : '';
    const useSegmented = Boolean(api && endpointBase && shots.length);

    let pollTimer = null;
    const stopPolling = () => {
        if (pollTimer) {
            clearInterval(pollTimer);
            pollTimer = null;
        }
    };

    const { drawer, close } = openDrawer({
        title: 'Render final',
        opener,
        className: 'plan-final-render',
        onClose: stopPolling,
        html: `
        <div class="plan-final-body">
            <div class="plan-final-summary">
                <strong>${esc(title)}</strong>
                <span>${Number(duration || 0).toFixed(2)} s · ${shots.length} ${shots.length === 1 ? 'shot' : 'shots'}${audioParts.length ? ` · ${audioParts.join(' + ')}` : ''}</span>
            </div>
            <label>Video model
                <select data-final-model aria-label="Video model">
                    <option value="">Choose a video model</option>
                    ${videoModels.map((m) => `<option value="${esc(m.id)}"${m.available ? '' : ' disabled'}>${esc(m.name)}${duration > m.duration_s ? ' (auto-chained)' : ''}</option>`).join('')}
                </select>
            </label>
            <div class="plan-final-toggles">
                <label class="plan-previz-check">
                    <input type="checkbox" data-final-chain checked>
                    <span>Chain last frame into next segment</span>
                </label>
                <label class="plan-previz-check">
                    <input type="checkbox" data-final-overlays${textLayerCount ? ' checked' : ''}>
                    <span>Burn Cutroom text overlays cleanly in FFmpeg${textLayerCount ? ` (${textLayerCount})` : ''}</span>
                </label>
                <label class="plan-previz-check">
                    <input type="checkbox" data-final-duck checked>
                    <span>Auto-duck music during voiceover layers</span>
                </label>
            </div>
            ${closing ? `<p class="plan-final-hint">Final assembly holds the last storyboard image from ${closing.at.toFixed(2)} s.${audioNote}</p>`
                : audioNote ? `<p class="plan-final-hint">${audioNote.trim()}</p>` : ''}
            <section class="plan-final-chain" data-final-chain-plan hidden></section>
            <div class="plan-previz-versions" data-final-versions hidden></div>
            <div class="plan-final-output" data-final-output hidden></div>
            <section class="plan-final-qa" data-final-qa hidden></section>
            <details><summary>Full storyboard &amp; Blender context</summary><pre tabindex="0">${esc(context)}</pre></details>
        </div>
        <footer>
            <p class="plan-final-hint" role="status" data-final-status></p>
            <button type="button" class="header-button" data-final-cancel hidden>Cancel</button>
            <button type="button" class="header-button primary" data-final-generate disabled>Render final</button>
        </footer>
    `,
    });

    const $ = (selector) => drawer.querySelector(selector);
    const picker = $('[data-final-model]');
    const chainCheck = $('[data-final-chain]');
    const overlayCheck = $('[data-final-overlays]');
    const duckCheck = $('[data-final-duck]');
    const chainPlanEl = $('[data-final-chain-plan]');
    const versionsEl = $('[data-final-versions]');
    const outputEl = $('[data-final-output]');
    const qaEl = $('[data-final-qa]');
    const statusEl = $('[data-final-status]');
    const cancelBtn = $('[data-final-cancel]');
    const generateBtn = $('[data-final-generate]');

    let versions = Array.isArray(initialVersions) ? [...initialVersions] : [];
    let selectedJob = latest || versions.at(-1) || null;
    let currentPlan = null;
    let promptOverrides = {};
    let planRevision = 0;

    const thumbByKey = new Map(candidates.map((c) => [c.key, c]));

    const mediaHref = (version, segment = null) => {
        const q = segment != null ? `?segment=${encodeURIComponent(segment)}` : '';
        if (endpointBase && /^v\d{3}$/.test(String(version || ''))) {
            return `/api${endpointBase}/jobs/${encodeURIComponent(version)}/media${q}`;
        }
        return videoUrl ? videoUrl(version) : '';
    };

    const renderChainPlan = (plan) => {
        if (!plan) {
            chainPlanEl.hidden = true;
            chainPlanEl.innerHTML = '';
            return;
        }
        chainPlanEl.hidden = false;
        const multiNote = plan.segment_count > 1
            ? `Storyboard (${Number(duration).toFixed(2)}s) exceeds ${plan.model_max_duration_s}s single-clip limit, split automatically into ${plan.segment_count} chained segments.`
            : `Single ${plan.model_max_duration_s}s clip covers ${Number(plan.active_motion_end).toFixed(2)}s motion.`;
        chainPlanEl.innerHTML = `
            <div class="plan-final-chain-head">
                <strong>Segment plan (${plan.segment_count} ${plan.segment_count === 1 ? 'segment' : 'segments'})</strong>
                <span class="plan-previz-badge">${esc(plan.cost_label || '')}</span>
            </div>
            <p class="plan-final-hint">${esc(multiNote)}</p>
            <div class="plan-final-seg-list">
                ${(plan.segments || []).map((seg) => {
                    const refsHtml = (seg.reference_screens || []).map((rk) => {
                        if (rk === '__chain_prev__') return `<span class="plan-seg-ref-pill">Chained from Seg ${seg.index} end</span>`;
                        const cand = thumbByKey.get(rk);
                        return cand
                            ? `<span class="plan-seg-ref-pill"><img src="${esc(cand.thumb)}" alt="">${esc(cand.label)}</span>`
                            : `<span class="plan-seg-ref-pill">${esc(rk)}</span>`;
                    }).join('');
                    const val = promptOverrides[seg.index] ?? seg.prompt;
                    return `
                        <div class="plan-final-seg-card">
                            <div class="plan-final-seg-head">
                                <strong>Seg ${seg.index + 1} (${Number(seg.start_s).toFixed(2)}s - ${Number(seg.end_s).toFixed(2)}s)</strong>
                                <span>${esc((seg.shots || []).join(' · '))}</span>
                            </div>
                            ${refsHtml ? `<div class="plan-final-seg-refs">${refsHtml}</div>` : ''}
                            <details>
                                <summary>Segment brief (${val.length} chars)</summary>
                                <textarea rows="3" data-seg-prompt="${seg.index}">${esc(val)}</textarea>
                            </details>
                        </div>
                    `;
                }).join('')}
            </div>
        `;
        chainPlanEl.querySelectorAll('[data-seg-prompt]').forEach((box) => {
            box.addEventListener('input', () => {
                promptOverrides[box.dataset.segPrompt] = box.value;
            });
        });
    };

    const renderQaReport = (job) => {
        if (!job || !job.version || job.status !== 'completed' || !job.has_video) {
            qaEl.hidden = true;
            qaEl.innerHTML = '';
            return;
        }
        qaEl.hidden = false;
        const report = job.qa_report;
        if (!report) {
            qaEl.innerHTML = `
                <div class="plan-qa-head">
                    <strong>Multimodal QA (GPT-6.3 Astra)</strong>
                    <button type="button" class="header-button" data-final-audit-quote>Audit video &amp; audio sync</button>
                </div>
                <p class="plan-final-hint">Watches the final MP4 alongside your soundtrack and Film Bible to flag continuity breaks or beat drift.</p>
                <div data-final-audit-confirm hidden></div>
            `;
            qaEl.querySelector('[data-final-audit-quote]')?.addEventListener('click', () => quoteAudit(job));
            return;
        }

        const verdictClass = report.verdict === 'pass' ? 'is-ready' : 'is-warn';
        const segVerdicts = report.segment_verdicts || [];
        qaEl.innerHTML = `
            <div class="plan-qa-head">
                <strong>GPT-6.3 Astra Continuity QA</strong>
                <span class="plan-previz-badge ${verdictClass}">${esc(String(report.overall_score ?? 0))}/100 · ${esc(report.verdict || '')}</span>
                <button type="button" class="header-button" data-final-audit-quote>Re-audit</button>
            </div>
            <p class="plan-final-hint">${esc(report.summary || '')}</p>
            ${report.audio_sync_notes ? `<p class="plan-final-hint"><strong>Audio sync:</strong> ${esc(report.audio_sync_notes)}</p>` : ''}
            ${report.visual_continuity_notes ? `<p class="plan-final-hint"><strong>Continuity:</strong> ${esc(report.visual_continuity_notes)}</p>` : ''}
            ${(report.issues || []).length ? `<ul class="plan-qa-issues">${report.issues.map((iss) => `<li><strong>${Number(iss.timestamp_s || 0).toFixed(1)}s (${esc(iss.category || '')}):</strong> ${esc(iss.detail || '')}</li>`).join('')}</ul>` : ''}
            ${segVerdicts.length ? `<div class="plan-qa-segments">${segVerdicts.map((sv) => {
                const idx = Number(sv.segment_index || 0);
                const failed = String(sv.status || '').toLowerCase() === 'fail';
                return `
                    <div class="plan-qa-seg-row">
                        <div>
                            <span class="plan-previz-badge ${failed ? 'is-missing' : 'is-ready'}">Seg ${idx + 1}: ${esc(sv.status || 'pass')}</span>
                            <span class="plan-final-hint">${esc(sv.note || '')}</span>
                        </div>
                        <button type="button" class="header-button" data-regen-seg="${idx}" data-regen-fix="${esc(sv.suggested_prompt_fix || '')}">Regenerate Seg ${idx + 1}</button>
                    </div>
                `;
            }).join('')}</div>` : ''}
            <div data-final-audit-confirm hidden></div>
        `;
        qaEl.querySelector('[data-final-audit-quote]')?.addEventListener('click', () => quoteAudit(job));
        qaEl.querySelectorAll('[data-regen-seg]').forEach((btn) => {
            btn.addEventListener('click', () => regenSegment(job, Number(btn.dataset.regenSeg), btn.dataset.regenFix || ''));
        });
    };

    const quoteAudit = async (job) => {
        const confirmBox = qaEl.querySelector('[data-final-audit-confirm]');
        if (!confirmBox) return;
        try {
            const quote = await api(`${endpointBase}/jobs/${encodeURIComponent(job.version)}/audit`, {
                method: 'POST',
                body: { dry_run: true },
            });
            if (!quote.available) {
                statusEl.textContent = 'Configure an OpenAI API key in Settings to run GPT-6.3 Astra QA.';
                return;
            }
            confirmBox.hidden = false;
            confirmBox.innerHTML = `
                <div class="plan-qa-quote">
                    <span>Audit ${esc(job.version)} with GPT-6.3 Astra (${esc(quote.cost_label || '~$0.03')})?</span>
                    <button type="button" class="header-button primary" data-final-audit-run>Run Astra audit</button>
                </div>
            `;
            confirmBox.querySelector('[data-final-audit-run]')?.addEventListener('click', async () => {
                confirmBox.innerHTML = '<span class="plan-final-hint">GPT-6.3 Astra is watching the video &amp; listening to the soundtrack...</span>';
                try {
                    const res = await api(`${endpointBase}/jobs/${encodeURIComponent(job.version)}/audit`, {
                        method: 'POST',
                        body: { dry_run: false },
                    });
                    job.qa_report = res.report;
                    renderQaReport(job);
                    statusEl.textContent = `${job.version}: Astra QA audit finished.`;
                } catch (err) {
                    confirmBox.innerHTML = `<span class="plan-final-hint">${esc(err?.message || 'Astra audit failed.')}</span>`;
                }
            });
        } catch (err) {
            statusEl.textContent = err?.message || 'Could not quote Astra audit.';
        }
    };

    const regenSegment = async (job, segmentIndex, suggestedFix) => {
        try {
            statusEl.textContent = `Cloning passing segments for $0 and regenerating Seg ${segmentIndex + 1}...`;
            const nextJob = await api(`${endpointBase}/jobs/${encodeURIComponent(job.version)}/segments/${segmentIndex}/regenerate`, {
                method: 'POST',
                body: { prompt_override: suggestedFix || null },
            });
            upsertJob(nextJob);
            startPolling(nextJob.version);
        } catch (err) {
            statusEl.textContent = err?.message || 'Could not regenerate segment.';
            toast?.(statusEl.textContent, 'error');
        }
    };

    const renderVersionStrip = () => {
        if (!versions.length) {
            versionsEl.hidden = true;
            versionsEl.innerHTML = '';
            return;
        }
        versionsEl.hidden = false;
        versionsEl.innerHTML = `<span class="plan-previz-ver-label">Renders</span>` + versions.map((v) => {
            const active = selectedJob?.version === v.version;
            return `<button type="button" class="header-button plan-previz-ver-chip${active ? ' is-active' : ''}" data-final-ver="${esc(v.version)}">${esc(v.version)}</button>`;
        }).join('');
        versionsEl.querySelectorAll('[data-final-ver]').forEach((btn) => {
            btn.addEventListener('click', () => {
                const found = versions.find((v) => v.version === btn.dataset.finalVer);
                if (found) {
                    selectedJob = found;
                    renderJobOutput(found);
                }
            });
        });
    };

    const renderJobOutput = (job) => {
        renderVersionStrip();
        if (!job) {
            outputEl.hidden = true;
            qaEl.hidden = true;
            cancelBtn.hidden = true;
            return;
        }
        // Legacy single-clip render shape fallback
        if (!job.version && job.screen_key) {
            outputEl.hidden = false;
            const href = mediaHref(job.screen_key);
            outputEl.innerHTML = `<strong>Latest final render</strong><video controls playsinline preload="metadata" tabindex="0" aria-label="Final render" src="${esc(href)}"></video>
                <a class="header-button" tabindex="0" href="${esc(href)}" download="${esc(job.screen_key)}.mp4">Download MP4</a>`;
            return;
        }

        outputEl.hidden = false;
        const isActive = job.status === 'queued' || job.status === 'running';
        cancelBtn.hidden = !isActive;
        const canResume = job.status === 'failed' || job.status === 'cancelled';
        const allSegsDone = (job.segments || []).length > 0 && (job.segments || []).every((s) => s.status === 'completed');

        const segChips = (job.segments || []).map((s) => {
            const cls = s.status === 'completed' ? 'is-ready' : s.status === 'failed' ? 'is-missing' : s.status === 'running' ? 'is-active' : '';
            return `<span class="plan-previz-badge ${cls}">Seg ${s.index + 1}: ${esc(s.status)}</span>`;
        }).join('');

        const href = job.has_video ? mediaHref(job.version) : '';
        const warningsHtml = (job.warnings || []).length
            ? `<p class="plan-final-hint">${esc(job.warnings.join(' '))}</p>` : '';

        outputEl.innerHTML = `
            <div class="plan-final-job-head">
                <strong>${esc(job.version)} · ${esc(job.model_name || job.model_id || '')}</strong>
                <span class="plan-previz-badge">${esc(job.status)}</span>
            </div>
            ${segChips ? `<div class="plan-final-job-segs">${segChips}</div>` : ''}
            ${job.error ? `<p class="plan-final-hint plan-final-err">${esc(job.error)}</p>` : ''}
            ${warningsHtml}
            ${href ? `<video controls playsinline preload="metadata" tabindex="0" aria-label="Final render ${esc(job.version)}" src="${esc(href)}"></video>` : ''}
            <div class="plan-previz-actions">
                ${href ? `<a class="header-button" tabindex="0" href="${esc(href)}" download="board-${esc(job.board_id)}-${esc(job.version)}-final.mp4">Download MP4</a>` : ''}
                ${href && !isActive ? `<button type="button" class="header-button" data-final-toggle-patch>Patch range</button>` : ''}
                ${href && !isActive ? `<button type="button" class="header-button" data-final-toggle-tail>Extend tail</button>` : ''}
                ${href && !isActive ? `<button type="button" class="header-button" data-final-promote>Promote to storyboard</button>` : ''}
                ${href && !isActive ? `<button type="button" class="header-button" data-final-broadcast>Export Social (16:9 / 9:16 / 1:1)</button>` : ''}
                ${allSegsDone && !isActive ? `<button type="button" class="header-button" data-final-reassemble>$0 Re-assemble (audio &amp; overlays)</button>` : ''}
                ${canResume ? `<button type="button" class="header-button primary" data-final-resume>Resume unfinished segments</button>` : ''}
            </div>
            <div class="plan-final-job-segs" data-final-broadcast-out hidden></div>
            <div class="plan-final-inline-panel" data-final-patch-panel hidden>
                <strong>Surgical range patch (${esc(job.version)})</strong>
                <div class="plan-final-inline-row">
                    <label>Start (s)<input type="number" step="0.1" min="0" value="${Number(initialPatchRange?.[0] ?? 0).toFixed(2)}" data-patch-start></label>
                    <label>End (s)<input type="number" step="0.1" min="0.5" value="${Number(initialPatchRange?.[1] ?? Math.min(3, Number(job.duration_s || duration || 3))).toFixed(2)}" data-patch-end></label>
                </div>
                <label>Model
                    <select data-patch-model>
                        ${videoModels.map((m) => `<option value="${esc(m.id)}"${m.id.includes('kling-4.0') ? ' selected' : ''}${m.available ? '' : ' disabled'}>${esc(m.name)}</option>`).join('')}
                    </select>
                </label>
                <label>Patch direction<textarea rows="2" data-patch-prompt placeholder="Describe the exact fix for this time range..."></textarea></label>
                <p class="plan-final-hint" data-patch-quote></p>
                <div class="plan-previz-actions">
                    <button type="button" class="header-button" data-patch-dry-run>Quote ($0)</button>
                    <button type="button" class="header-button primary" data-patch-run>Run surgical patch</button>
                </div>
            </div>
            <div class="plan-final-inline-panel" data-final-tail-panel hidden>
                <strong>Extend living idle tail (${esc(job.version)})</strong>
                <div class="plan-final-inline-row">
                    <label>Add seconds
                        <select data-tail-seconds>
                            <option value="2" selected>+2.0s</option>
                            <option value="3">+3.0s</option>
                            <option value="5">+5.0s</option>
                        </select>
                    </label>
                    <label>Model
                        <select data-tail-model>
                            ${videoModels.map((m) => `<option value="${esc(m.id)}"${m.id.includes('kling-2.6/image-to-video') ? ' selected' : ''}${m.available ? '' : ' disabled'}>${esc(m.name)}</option>`).join('')}
                        </select>
                    </label>
                </div>
                <label>Idle motion prompt<textarea rows="2" data-tail-prompt>Subtle living idle hold: gentle breathing, tiny ear flicks, swirling ambient reflections, locked framing.</textarea></label>
                <p class="plan-final-hint" data-tail-quote></p>
                <div class="plan-previz-actions">
                    <button type="button" class="header-button" data-tail-dry-run>Quote ($0)</button>
                    <button type="button" class="header-button primary" data-tail-run>Extend tail</button>
                </div>
            </div>
        `;

        const patchPanel = outputEl.querySelector('[data-final-patch-panel]');
        const tailPanel = outputEl.querySelector('[data-final-tail-panel]');
        if (initialPatchRange && patchPanel) {
            patchPanel.hidden = false;
        }
        outputEl.querySelector('[data-final-toggle-patch]')?.addEventListener('click', () => {
            if (!patchPanel) return;
            patchPanel.hidden = !patchPanel.hidden;
            if (tailPanel) tailPanel.hidden = true;
        });
        outputEl.querySelector('[data-final-toggle-tail]')?.addEventListener('click', () => {
            if (!tailPanel) return;
            tailPanel.hidden = !tailPanel.hidden;
            if (patchPanel) patchPanel.hidden = true;
        });
        const runPatch = async (dryRun) => {
            const qEl = outputEl.querySelector('[data-patch-quote]');
            const body = {
                start_s: Number(outputEl.querySelector('[data-patch-start]')?.value || 0),
                end_s: Number(outputEl.querySelector('[data-patch-end]')?.value || 3),
                model_id: outputEl.querySelector('[data-patch-model]')?.value || '',
                prompt: outputEl.querySelector('[data-patch-prompt]')?.value || '',
                dry_run: dryRun,
            };
            if (qEl) qEl.textContent = dryRun ? 'Checking capabilities and credit cost...' : 'Running surgical range patch...';
            try {
                const res = await api(`${endpointBase}/jobs/${encodeURIComponent(job.version)}/patch-range`, { method: 'POST', body });
                if (dryRun) {
                    const pf = res?.preflight || {};
                    const notes = [...(pf.blockers || []), ...(pf.warnings || [])].join(' ');
                    if (qEl) qEl.textContent = `${pf.cost_label || ''} ${notes}`.trim();
                } else {
                    upsertJob(res);
                    if (res?.has_video) onFinalReady?.(res);
                    toast?.(`Patched ${res.version} cleanly.`, 'success');
                }
            } catch (err) {
                if (qEl) qEl.textContent = err?.message || 'Patch request failed.';
            }
        };
        outputEl.querySelector('[data-patch-dry-run]')?.addEventListener('click', () => runPatch(true));
        outputEl.querySelector('[data-patch-run]')?.addEventListener('click', () => runPatch(false));

        const runTail = async (dryRun) => {
            const qEl = outputEl.querySelector('[data-tail-quote]');
            const body = {
                extend_s: Number(outputEl.querySelector('[data-tail-seconds]')?.value || 2),
                model_id: outputEl.querySelector('[data-tail-model]')?.value || 'kie:kling-2.6/image-to-video',
                prompt: outputEl.querySelector('[data-tail-prompt]')?.value || '',
                dry_run: dryRun,
            };
            if (qEl) qEl.textContent = dryRun ? 'Checking tail extension quote...' : 'Extending living idle tail...';
            try {
                const res = await api(`${endpointBase}/jobs/${encodeURIComponent(job.version)}/extend-tail`, { method: 'POST', body });
                if (dryRun) {
                    const pf = res?.preflight || {};
                    const notes = [...(pf.blockers || []), ...(pf.warnings || [])].join(' ');
                    if (qEl) qEl.textContent = `${pf.cost_label || ''} ${notes}`.trim();
                } else {
                    upsertJob(res);
                    if (res?.has_video) onFinalReady?.(res);
                    toast?.(`Extended tail in ${res.version}.`, 'success');
                }
            } catch (err) {
                if (qEl) qEl.textContent = err?.message || 'Tail extension failed.';
            }
        };
        outputEl.querySelector('[data-tail-dry-run]')?.addEventListener('click', () => runTail(true));
        outputEl.querySelector('[data-tail-run]')?.addEventListener('click', () => runTail(false));

        outputEl.querySelector('[data-final-promote]')?.addEventListener('click', async (ev) => {
            const btn = ev.currentTarget;
            btn.disabled = true;
            statusEl.textContent = `Promoting ${job.version} frames to storyboard...`;
            try {
                const res = await api(`${endpointBase}/jobs/${encodeURIComponent(job.version)}/promote`, { method: 'POST', body: {} });
                statusEl.textContent = `Promoted ${job.version} (${res.duration_s}s, ${(res.shot_keys || []).length} shots synced).`;
                toast?.(`Promoted ${job.version} to storyboard.`, 'success');
                onPromoted?.(res);
            } catch (err) {
                statusEl.textContent = err?.message || 'Could not promote final render.';
                toast?.(statusEl.textContent, 'error');
            } finally {
                btn.disabled = false;
            }
        });

        outputEl.querySelector('[data-final-broadcast]')?.addEventListener('click', async (ev) => {
            const btn = ev.currentTarget;
            const outRow = outputEl.querySelector('[data-final-broadcast-out]');
            btn.disabled = true;
            statusEl.textContent = `Exporting 16:9, 9:16, and 1:1 broadcast variants (-14 LUFS)...`;
            try {
                const res = await api(`${endpointBase}/jobs/${encodeURIComponent(job.version)}/broadcast`, { method: 'POST', body: {} });
                if (outRow && res?.outputs) {
                    outRow.innerHTML = Object.entries(res.outputs).map(([aspect, info]) => {
                        const ok = Boolean(info?.qa?.ok);
                        const cls = ok ? 'is-ready' : 'is-missing';
                        const resTxt = info?.qa?.resolution || `${info?.width}x${info?.height}`;
                        return `<span class="plan-previz-badge ${cls}">${esc(aspect)} (${esc(resTxt)}) · ${ok ? 'QA Pass' : 'QA Fail'}</span>`;
                    }).join('');
                    outRow.hidden = false;
                }
                statusEl.textContent = res?.ok
                    ? `Broadcast exports ready for ${job.version} (16:9, 9:16, 1:1 · QA passed).`
                    : `Broadcast export finished for ${job.version} with QA warnings.`;
                toast?.(statusEl.textContent, res?.ok ? 'success' : 'error');
            } catch (err) {
                statusEl.textContent = err?.message || 'Could not export social formats.';
                toast?.(statusEl.textContent, 'error');
            } finally {
                btn.disabled = false;
            }
        });

        outputEl.querySelector('[data-final-reassemble]')?.addEventListener('click', async () => {
            try {
                statusEl.textContent = 'Re-assembling existing segments via FFmpeg ($0)...';
                const reassembled = await api(`${endpointBase}/jobs/${encodeURIComponent(job.version)}/reassemble`, {
                    method: 'POST',
                    body: {
                        closing_frame: closing?.key || null,
                        closing_at_s: closing?.at || null,
                        burn_overlays: overlayCheck.checked,
                        duck_audio: duckCheck.checked,
                    },
                });
                upsertJob(reassembled);
                if (reassembled?.has_video) onFinalReady?.(reassembled);
                toast?.(`Re-assembled ${reassembled.version} for $0.00.`, 'success');
                statusEl.textContent = `${reassembled.version}: FFmpeg re-assembly complete ($0.00).`;
            } catch (err) {
                statusEl.textContent = err?.message || 'Could not re-assemble.';
                toast?.(statusEl.textContent, 'error');
            }
        });

        outputEl.querySelector('[data-final-resume]')?.addEventListener('click', async () => {
            try {
                statusEl.textContent = `Resuming ${job.version} from saved segment progress...`;
                const resumed = await api(`${endpointBase}/jobs/${encodeURIComponent(job.version)}/resume`, { method: 'POST', body: {} });
                upsertJob(resumed);
                startPolling(resumed.version);
            } catch (err) {
                statusEl.textContent = err?.message || 'Could not resume render.';
                toast?.(statusEl.textContent, 'error');
            }
        });

        renderQaReport(job);
    };

    const upsertJob = (job) => {
        if (!job?.version) return;
        versions = [...versions.filter((v) => v.version !== job.version), job];
        selectedJob = job;
        renderJobOutput(job);
    };

    const startPolling = (version) => {
        stopPolling();
        pollTimer = setInterval(async () => {
            if (!drawer.isConnected) {
                stopPolling();
                return;
            }
            try {
                const fresh = await api(`${endpointBase}/jobs/${encodeURIComponent(version)}`);
                upsertJob(fresh);
                if (fresh.status === 'completed') {
                    stopPolling();
                    generateBtn.disabled = false;
                    if (fresh?.has_video) onFinalReady?.(fresh);
                    statusEl.textContent = `${fresh.version}: Final render ready.`;
                    toast?.(`Final video ${fresh.version} saved.`, 'success');
                } else if (fresh.status === 'failed' || fresh.status === 'cancelled') {
                    stopPolling();
                    generateBtn.disabled = false;
                    statusEl.textContent = fresh.error || `Render ${fresh.version} ${fresh.status}.`;
                }
            } catch {
                /* keep polling next tick */
            }
        }, 2500);
    };

    const refreshPlan = async () => {
        const rev = ++planRevision;
        const model = videoModels.find((m) => m.id === picker.value);
        currentPlan = null;
        generateBtn.disabled = true;
        if (!model) {
            renderChainPlan(null);
            statusEl.textContent = videoModels.length ? '' : 'No video models found in catalog.';
            return;
        }
        if (!useSegmented) {
            generateBtn.disabled = false;
            return;
        }
        statusEl.textContent = 'Planning segment chain and cost estimate...';
        try {
            const plan = await api(`${endpointBase}/plan`, {
                method: 'POST',
                body: {
                    model_id: model.id,
                    duration_s: Number(duration || 5),
                    shots,
                    closing_frame: closing?.key || null,
                    closing_at_s: closing?.at || null,
                    chain_frames: chainCheck.checked,
                    burn_overlays: overlayCheck.checked,
                    duck_audio: duckCheck.checked,
                },
            });
            if (rev !== planRevision) return;
            currentPlan = plan;
            renderChainPlan(plan);
            statusEl.textContent = plan.available
                ? `Estimated cost: ${plan.cost_label}`
                : `${plan.model_name} API key is not configured in Settings.`;
            generateBtn.disabled = !plan.available;
        } catch (err) {
            if (rev === planRevision) statusEl.textContent = err?.message || 'Could not plan segments.';
        }
    };

    picker.addEventListener('change', refreshPlan);
    chainCheck.addEventListener('change', refreshPlan);
    overlayCheck.addEventListener('change', refreshPlan);
    duckCheck.addEventListener('change', refreshPlan);

    cancelBtn.addEventListener('click', async () => {
        if (!selectedJob?.version || !endpointBase) return;
        cancelBtn.disabled = true;
        try {
            const cancelled = await api(`${endpointBase}/jobs/${encodeURIComponent(selectedJob.version)}/cancel`, { method: 'POST', body: {} });
            stopPolling();
            upsertJob(cancelled);
            generateBtn.disabled = false;
            statusEl.textContent = `${cancelled.version}: Cancellation requested.`;
        } catch (err) {
            statusEl.textContent = err?.message || 'Could not cancel.';
        } finally {
            cancelBtn.disabled = false;
        }
    });

    generateBtn.addEventListener('click', async () => {
        if (generateBtn.disabled) return;
        const model = videoModels.find((m) => m.id === picker.value);
        if (!model) return;
        generateBtn.disabled = true;
        if (useSegmented) {
            statusEl.textContent = 'Starting durable final render job...';
            try {
                const job = await api(`${endpointBase}/jobs`, {
                    method: 'POST',
                    body: {
                        model_id: model.id,
                        duration_s: Number(duration || 5),
                        shots,
                        closing_frame: closing?.key || null,
                        closing_at_s: closing?.at || null,
                        chain_frames: chainCheck.checked,
                        burn_overlays: overlayCheck.checked,
                        duck_audio: duckCheck.checked,
                        prompt_overrides: promptOverrides,
                    },
                });
                upsertJob(job);
                startPolling(job.version);
                statusEl.textContent = `Rendering ${job.version} (${job.segment_count} segment${job.segment_count === 1 ? '' : 's'}) in background...`;
            } catch (err) {
                statusEl.textContent = err?.message || 'Could not start final render job.';
                generateBtn.disabled = false;
            }
            return;
        }
        // Fallback for legacy single-clip callers
        if (submit) {
            try {
                const output = await submit({
                    run_id: crypto.randomUUID().replaceAll('-', ''),
                    model_id: model.id,
                    prompt: context,
                    reference_screens: defaultRefs.slice(0, model.max_images || 0),
                    duration_s: duration,
                    ...(closing ? { closing_frame: closing.key, closing_at_s: closing.at } : {}),
                    dry_run: false,
                });
                if (!output.ok) throw new Error('Render did not complete.');
                renderJobOutput(output);
                statusEl.textContent = 'Final video saved.';
            } catch (err) {
                statusEl.textContent = err?.message || 'Render failed.';
                generateBtn.disabled = false;
            }
        }
    });

    renderJobOutput(selectedJob);
    if (selectedJob?.version && (selectedJob.status === 'queued' || selectedJob.status === 'running')) {
        startPolling(selectedJob.version);
    }
    if (!selectedJob && videoModels.some((m) => m.available)) {
        const preferred = videoModels.find((m) => m.available);
        if (preferred) {
            picker.value = preferred.id;
            void refreshPlan();
        }
    }
}
